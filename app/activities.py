"""Temporal-активности контроллера: реальные операции над NetBox,
Proxmox VE и Ansible.

Каждая активность получает {"op": <params>, "ctx": <результаты зависимостей>}
и возвращает словарь. Поле precond_ok (если есть) — результат проверки
предусловия (идёт в журнал для оценки P_miss).
"""
from __future__ import annotations

import functools
import json
import logging
import os
import socket
import subprocess
import threading
import time

from temporalio import activity
from temporalio.exceptions import ApplicationError

from app import metrics, spec as spec_mod
from app.config import Config
from app.netbox_client import NetBoxClient, NetBoxError
from app.proxmox_client import ProxmoxClient, ProxmoxError

# Лимит этапа установки ОС: 20 минут (требование методики эксперимента).
INSTALL_TIMEOUT_S = 1200
PING_TIMEOUT_S = 300


def _slug(name: str) -> str:
    return "".join(c if c.isalnum() or c == "-" else "-"
                   for c in name.lower()).strip("-")


def _nb() -> NetBoxClient:
    return NetBoxClient(Config.NETBOX_URL, Config.NETBOX_TOKEN)


def _pve() -> ProxmoxClient:
    return ProxmoxClient(
        Config.PROXMOX_HOST, Config.PROXMOX_PORT,
        Config.PROXMOX_TOKEN_ID, Config.PROXMOX_TOKEN_VALUE,
        node=Config.NODE, storage=Config.STORAGE_VM, bridge=Config.BRIDGE,
        root_password=Config.PROXMOX_ROOT_PASSWORD,
    )


def _paths() -> tuple:
    specs = os.path.join(Config.DATA_DIR, "specs")
    signals = os.path.join(Config.DATA_DIR, "signals")
    os.makedirs(specs, exist_ok=True)
    os.makedirs(signals, exist_ok=True)
    return specs, signals


LOG = logging.getLogger("controller")

# Блокировки от гонок при ПАРАЛЛЕЛЬНОЙ развёртке нескольких ВМ:
# все активности одного controller-процесса, поэтому lock достаточен.
_IP_LOCK = threading.Lock()
_PVE_LOCK = threading.Lock()


def _logged(fn):
    """Логирует старт, завершение и сбой каждой операции (контроль выполнения)."""
    name = fn.__name__

    @functools.wraps(fn)
    def wrapper(params: dict) -> dict:
        t0 = time.monotonic()
        vm = (params.get("op") or {}).get("vm_name", "")
        LOG.info("[op] %s: старт %s", name, vm)
        try:
            res = fn(params)
        except Exception as exc:
            LOG.error("[op] %s: СБОЙ %s — %s", name, vm, exc)
            raise
        LOG.info("[op] %s: готово %s за %.1f c", name, vm,
                 time.monotonic() - t0)
        return res

    return wrapper


# ============================ основные операции ============================

@activity.defn
@_logged
def check_env(params: dict) -> dict:
    """Предусловия развёртывания (глава 1, P_miss)."""
    out = {"precond_ok": True}
    try:
        out["netbox"] = _nb().status().get("netbox-version", "?")
    except NetBoxError as exc:
        out["netbox_error"] = str(exc)
        out["precond_ok"] = False
    try:
        out["proxmox"] = _pve().version().get("version", "?")
    except ProxmoxError as exc:
        out["proxmox_error"] = str(exc)
        out["precond_ok"] = False
    if not out["precond_ok"]:
        raise ApplicationError(
            f"Нарушены предусловия развёртывания: {out}", non_retryable=True)
    out["stats"] = metrics.op_stats()
    return out


@activity.defn
@_logged
def allocate_ip(params: dict) -> dict:
    """Атомарное выделение IP: под замком, строгое создание (без «проверил-
    потом-создал»); при занятости адреса берём следующий из пула.

    В режиме net_mode=dhcp адрес ВМ выдаёт DHCP-сервер сети: из пула
    ничего не резервируем (фактический адрес сообщит ВМ на первой загрузке
    через report-ip.service, его примет этап resolve_ip)."""
    op = params.get("op") or {}
    if op.get("net_mode") == "dhcp":
        return {"ip": None, "ip_id": None, "net_mode": "dhcp",
                "precond_ok": True}
    with _IP_LOCK:
        nb = _nb()
        prefix_id = nb.ensure_prefix(Config.PREFIX)
        ip, ip_id, last_err = None, None, None
        for _ in range(6):
            ip = nb.available_ip(prefix_id, Config.IPAM_FIRST, Config.IPAM_LAST)
            if ip is None:
                raise ApplicationError(
                    f"Предусловие нарушено: в пуле {Config.IPAM_FIRST}.."
                    f"{Config.IPAM_LAST} нет свободных IP (NetBox)",
                    non_retryable=True)
            try:
                ip_id = nb.create_ip_strict(
                    ip, f"выделена ВМ {op.get('vm_name', '?')}")
                break
            except NetBoxError as exc:
                last_err = exc
                LOG.info("[op] allocate_ip: адрес %s занят (гонка), беру "
                         "следующий из пула", ip)
        else:
            raise ApplicationError(
                f"allocate_ip: не удалось выделить уникальный IP: {last_err}",
                non_retryable=True)
    return {"ip": ip, "ip_id": ip_id, "net_mode": "static",
            "precond_ok": True}


@activity.defn
@_logged
def create_device_record(params: dict) -> dict:
    op = params.get("op") or {}
    nb = _nb()
    site_id = nb.ensure_site(Config.SITE_NAME, _slug(Config.SITE_NAME))
    mfr_id = nb.ensure_manufacturer("Lab", "lab")
    type_id = nb.ensure_device_type("vm-debian13", mfr_id)
    plat_id = nb.ensure_platform("Debian 13", "debian-13")
    role_id = nb.ensure_device_role(op.get("role", "web"), _slug(op.get("role", "web")))
    device_id = nb.create_device(op["vm_name"], role_id, site_id, type_id, plat_id)
    iface_id = nb.create_interface(device_id, "eth0")
    return {"device_id": device_id, "interface_id": iface_id}


@activity.defn
@_logged
def create_vm(params: dict) -> dict:
    """Создание ВМ по профилю (слайд 07): 1..4 диска с шинами scsi/sata/virtio,
    модель NIC virtio/e1000, сеть static/dhcp."""
    op = params.get("op") or {}
    ctx = params.get("ctx") or {}
    ip = ctx.get("ip")  # None => dhcp: адрес выдаст DHCP, примет resolve_ip
    with _PVE_LOCK:  # next_vmid -> create -> start атомарно (параллельные ВМ)
        pve = _pve()
        vmid = pve.next_vmid()
        append = (f"auto=true priority=critical "
                  f"url=http://{Config.CTRL_IP}:{Config.CTRL_HTTP_PORT}"
                  f"/preseed/{vmid}.cfg")
        args = (f'-kernel {Config.DI_KERNEL} -initrd {Config.DI_INITRD} '
                f'-append "{append}"')
        disks = op.get("disks") or [{"size_gb": Config.VM_DISK, "bus": "scsi"}]
        # VMID может быть повторно использован PVE после отката. Удаляем
        # оставшийся от прежней установки сигнал до запуска установщика.
        _, signals = _paths()
        stale_signal = os.path.join(signals, f"boot2disk-{vmid}")
        try:
            os.remove(stale_signal)
            LOG.warning("create_vm: удалён устаревший сигнал %s", stale_signal)
        except FileNotFoundError:
            pass

        pve.create_vm(vmid, op["vm_name"], op.get("cores", Config.VM_CORES),
                      op.get("memory", Config.VM_MEMORY), disks,
                      op.get("nic_model", "virtio"), args)
        specs, _ = _paths()
        with open(os.path.join(specs, f"{vmid}.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"vmid": vmid, "name": op["vm_name"], "ip": ip,
                       "net_mode": op.get("net_mode", "static"),
                       "netmask": Config.NETMASK, "gateway": Config.GATEWAY,
                       "dns": Config.DNS,
                       "boot_dev": spec_mod.boot_disk_dev(
                           {"disks": disks}),
                       "boot_key": spec_mod.boot_disk_key(
                           {"disks": disks})}, f)
        pve.start_vm(vmid)
    LOG.info("[op] create_vm: ВМ %s (vmid %s) запущена: диски %s, NIC %s, "
             "сеть %s", op["vm_name"], vmid,
             ", ".join(f"{d['bus']}:{d['size_gb']}G" for d in disks),
             op.get("nic_model", "virtio"), op.get("net_mode", "static"))
    return {"vmid": vmid, "precond_ok": True}


@activity.defn
@_logged
def wait_install(params: dict) -> dict:
    """Этап установки ОС (лимит 20 минут).

    Ждёт сигнал boot2disk от debian-installer (late_command дёргает
    GET /boot2disk/{vmid} у контроллера). Установщик настроен на poweroff
    по завершении (preseed debian-installer/exit/poweroff), поэтому после
    сигнала ВМ сама выключается; если poweroff не сработал — глушим принудительно.
    Переключение на загрузку с диска делает следующий этап boot_from_disk."""
    ctx = params.get("ctx") or {}
    vmid = ctx.get("vmid")
    if not vmid:
        raise ApplicationError("wait_install: нет vmid в контексте",
                               non_retryable=True)
    _, signals = _paths()
    signal = os.path.join(signals, f"boot2disk-{vmid}")
    deadline = time.monotonic() + INSTALL_TIMEOUT_S
    t_start = time.monotonic()
    t_log = 0.0
    while time.monotonic() < deadline:
        try:
            activity.heartbeat()
        except Exception:
            pass
        if os.path.exists(signal):
            break
        now = time.monotonic()
        if now - t_log >= 60:
            LOG.info("[op] wait_install: vmid %s — установка идёт, %.0f/1200 c",
                     vmid, now - t_start)
            t_log = now
        time.sleep(5)
    else:
        raise ApplicationError(
            f"Установка не завершилась: сигнал boot2disk не получен за 1200 с "
            f"(лимит этапа — 20 минут, vmid {vmid}). Смотрите docker compose "
            f"logs controller и qm config {vmid}", non_retryable=True)
    LOG.info("[op] wait_install: vmid %s — сигнал получен за %.0f c, "
             "ждём выключения ВМ", vmid, time.monotonic() - t_start)
    pve = _pve()
    try:
        pve.wait_status(vmid, "stopped", 180)  # d-i сам выключает ВМ
    except ProxmoxError:
        LOG.warning("[op] wait_install: vmid %s не выключилась сама — стоп", vmid)
        pve.stop_vm(vmid)
        pve.wait_status(vmid, "stopped", 180)
    if os.path.exists(signal):
        os.remove(signal)
    return {"installed": True}


@activity.defn
@_logged
def boot_from_disk(params: dict) -> dict:
    """Переключает ВМ на загрузку с диска.

    Пока у ВМ задан args (-kernel/-initrd debian-installer), каждый запуск/
    ребут поднимает установщик снова («грузится в образ»). Здесь:
      1) ВМ остановлена (после wait_install);
      2) снимаем args (delete=args, root-only, билет root@pam);
      3) отсоединяем носитель установщика (ide2 и пр., если есть);
      4) фиксируем порядок загрузки — только диск (scsi0);
      5) запускаем ВМ и ждём running."""
    ctx = params.get("ctx") or {}
    vmid = ctx.get("vmid")
    if not vmid:
        raise ApplicationError("boot_from_disk: нет vmid в контексте",
                               non_retryable=True)
    # ключ загрузочного диска зависит от шины (scsi0/sata0/virtio0)
    specs, _ = _paths()
    boot_key = "scsi0"
    spec_path = os.path.join(specs, f"{vmid}.json")
    if os.path.exists(spec_path):
        with open(spec_path, encoding="utf-8") as f:
            boot_key = json.load(f).get("boot_key", "scsi0")
    pve = _pve()
    if pve.vm_status(vmid) == "running":
        pve.stop_vm(vmid)
    pve.wait_status(vmid, "stopped", 180)
    pve.clear_boot_args(vmid)
    media = [k for k in ("ide2", "sata3", "usb0")
             if k in (pve.vm_config(vmid) or {})]
    if media:
        LOG.info("[op] boot_from_disk: vmid %s — отсоединяю носитель: %s",
                 vmid, ", ".join(media))
        pve.delete_vm_config_keys(vmid, media)
    pve.set_boot_order(vmid, boot_key)
    pve.start_vm(vmid)
    pve.wait_status(vmid, "running", 300)
    LOG.info("[op] boot_from_disk: vmid %s — загрузка с диска (%s)", vmid,
             boot_key)
    return {"booted_from_disk": True}


@activity.defn
@_logged
def resolve_ip(params: dict) -> dict:
    """Регистрация фактического адреса ВМ (режим DHCP, слайд 07).

    На первой загрузке systemd-юнит report-ip.service (ставится preseed'ом)
    сообщает контроллеру адрес: GET /report-ip/{vmid}?ip=...  Файл-отчёт
    кладёт preseed_server. Здесь: ждём отчёт (до 180 c), регистрируем
    фактический IP в NetBox (адрес + интерфейс + primary IP)."""
    ctx = params.get("ctx") or {}
    op = params.get("op") or {}
    vmid = ctx.get("vmid")
    if not vmid:
        raise ApplicationError("resolve_ip: нет vmid в контексте",
                               non_retryable=True)
    reports = os.path.join(Config.DATA_DIR, "reports-ip")
    report = os.path.join(reports, str(vmid))
    deadline = time.monotonic() + 180
    ip = None
    while time.monotonic() < deadline:
        try:
            activity.heartbeat()
        except Exception:
            pass
        if os.path.exists(report):
            with open(report, encoding="utf-8") as f:
                ip = f.read().strip()
            break
        time.sleep(5)
    if not ip:
        raise ApplicationError(
            f"resolve_ip: ВМ {vmid} не сообщила адрес за 180 c "
            f"(report-ip.service не отработал?)")
    nb = _nb()
    device = nb.get_device(op["vm_name"])
    if not device:
        raise ApplicationError(f"resolve_ip: устройство {op['vm_name']} "
                               f"не найдено в NetBox", non_retryable=True)
    iface = (device.get("interfaces") or [None])[0]
    iface_id = None
    ifaces = nb._get_list("/dcim/interfaces/", {"device_id": device["id"]})
    if ifaces:
        iface_id = ifaces[0]["id"]
    ip_id = None
    try:
        ip_id = nb.create_ip_strict(ip, f"DHCP-адрес ВМ {op['vm_name']}")
    except NetBoxError:
        exist = nb._get_one("/ipam/ip-addresses/", {"address": ip})
        ip_id = exist["id"] if exist else None
    if ip_id and iface_id:
        nb.assign_ip(ip_id, iface_id)
    if ip_id:
        nb.patch_device(device["id"], {"primary_ip4": ip_id})
    LOG.info("[op] resolve_ip: ВМ %s (vmid %s) — фактический адрес %s "
             "зарегистрирован в NetBox", op["vm_name"], vmid, ip)
    try:
        os.remove(report)
    except OSError:
        pass
    return {"ip": ip, "ip_id": ip_id, "precond_ok": True}


def _tcp_open(ip: str, port: int, timeout: float = 4.0) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


@activity.defn
@_logged
def verify_ping(params: dict) -> dict:
    """Ожидание доступности ВМ после первой загрузки ОС.

    Debian запускает сеть и sshd заметно дольше, чем один ICMP-пинг. Ждём
    до пяти минут с heartbeat, чтобы не считать нормальную загрузку сбоем.
    """
    ctx = params.get("ctx") or {}
    ip = ctx.get("ip")
    if not ip:
        raise ApplicationError("verify_ping: нет ip в контексте",
                               non_retryable=True)
    deadline = time.monotonic() + PING_TIMEOUT_S
    method, rtt, last_log = "icmp", None, 0.0
    while time.monotonic() < deadline:
        try:
            activity.heartbeat()
        except Exception:
            pass
        try:
            proc = subprocess.run(["ping", "-c", "1", "-W", "2", ip],
                                  capture_output=True, text=True, timeout=10)
            ok = proc.returncode == 0
            for line in (proc.stdout or "").splitlines():
                if "rtt" in line or "round-trip" in line:
                    try:
                        rtt = float(line.split("=")[1].split("/")[1])
                    except (IndexError, ValueError):
                        pass
        except FileNotFoundError:
            method, ok = "tcp:22", _tcp_open(ip, 22)
        if ok:
            return {"ping_ok": True, "method": method, "rtt_ms": rtt}
        now = time.monotonic()
        if now - last_log >= 30:
            LOG.info("[op] verify_ping: %s ещё загружается, %.0f/%s c",
                     ip, PING_TIMEOUT_S - (deadline - now), PING_TIMEOUT_S)
            last_log = now
        time.sleep(5)
    raise ApplicationError(
        f"ВМ {ip} не отвечает с контроллера за {PING_TIMEOUT_S} с; проверьте "
        f"мост {Config.BRIDGE}, адрес {ip} и состояние ВМ")


@activity.defn
@_logged
def verify_network(params: dict) -> dict:
    """Проверка сети ВНУТРИ ВМ по SSH: адрес на интерфейсе, маршрут
    по умолчанию, доступность шлюза (ping), разрешение имён (DNS)."""
    ctx = params.get("ctx") or {}
    ip = ctx.get("ip")
    if not ip:
        raise ApplicationError("verify_network: нет ip в контексте",
                               non_retryable=True)
    gw = Config.GATEWAY
    key = os.path.join(Config.DATA_DIR, "ssh", "id_ed25519")
    remote = (
        "addr=$(ip -4 -o addr show scope global 2>/dev/null); "
        "route=$(ip route show default 2>/dev/null); "
        f"if ping -c 2 -W 2 {gw} >/dev/null 2>&1; then gwok=OK; else gwok=FAIL; fi; "
        "if getent hosts deb.debian.org >/dev/null 2>&1; then dnsok=OK; "
        "else dnsok=FAIL; fi; "
        'echo "ADDR|$addr"; echo "ROUTE|$route"; echo "GW|$gwok"; '
        'echo "DNS|$dnsok"'
    )
    cmd = ["ssh", "-i", key,
           "-o", "StrictHostKeyChecking=no",
           "-o", "UserKnownHostsFile=/dev/null",
           "-o", "ConnectTimeout=10", "-o", "BatchMode=yes",
           f"{Config.VM_USER}@{ip}", remote]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired as exc:
        raise ApplicationError(f"verify_network: SSH {ip} не ответил за 90 c"
                               ) from exc
    if proc.returncode != 0:
        raise ApplicationError(
            f"verify_network: SSH {Config.VM_USER}@{ip} недоступен "
            f"(код {proc.returncode}): {(proc.stderr or '')[-300:]}")
    parsed = {}
    for line in (proc.stdout or "").splitlines():
        tag, _, val = line.partition("|")
        if tag in ("ADDR", "ROUTE", "GW", "DNS"):
            parsed[tag] = val.strip()
    checks = {
        "ip_on_interface": ip in parsed.get("ADDR", ""),
        "default_route": bool(parsed.get("ROUTE")),
        "gateway_ping": parsed.get("GW") == "OK",
        "dns": parsed.get("DNS") == "OK",
    }
    LOG.info("[op] verify_network: %s — %s", ip,
             {k: ("ok" if v else "СБОЙ") for k, v in checks.items()})
    if not all(checks.values()):
        bad = ", ".join(k for k, v in checks.items() if not v)
        raise ApplicationError(
            f"Проверка сети ВМ {ip} не пройдена: {bad}. "
            f"ADDR={parsed.get('ADDR', '')!r} ROUTE={parsed.get('ROUTE', '')!r}",
            non_retryable=True)
    return {"network_ok": True, "checks": checks,
            "addr": parsed.get("ADDR", "")}


@activity.defn
@_logged
def wait_ssh(params: dict) -> dict:
    ctx = params.get("ctx") or {}
    ip = ctx.get("ip")
    if not ip:
        raise ApplicationError("wait_ssh: нет ip в контексте", non_retryable=True)
    deadline = time.monotonic() + 600
    t_start = time.monotonic()
    t_log = 0.0
    while time.monotonic() < deadline:
        try:
            activity.heartbeat()
        except Exception:
            pass
        try:
            with socket.create_connection((ip, 22), timeout=5):
                LOG.info("[op] wait_ssh: %s:22 отвечает", ip)
                return {"ssh_ready": True}
        except OSError:
            now = time.monotonic()
            if now - t_log >= 60:
                LOG.info("[op] wait_ssh: %s ещё не готов, %.0f/600 c",
                         ip, now - t_start)
                t_log = now
            time.sleep(5)
    raise ApplicationError(f"SSH на {ip}:22 не поднялся за 600 с")


@activity.defn
@_logged
def run_ansible(params: dict) -> dict:
    op = params.get("op") or {}
    ctx = params.get("ctx") or {}
    ip = ctx.get("ip")
    role = op.get("role", "web")
    if not ip:
        raise ApplicationError("run_ansible: нет ip в контексте",
                               non_retryable=True)
    playbook = f"/app/playbooks/{role}.yml"
    if not os.path.exists(playbook):
        raise ApplicationError(f"Нет плейбука для роли {role}: {playbook}",
                               non_retryable=True)
    key = os.path.join(Config.DATA_DIR, "ssh", "id_ed25519")
    env = dict(os.environ, ANSIBLE_HOST_KEY_CHECKING="False")
    cmd = ["ansible-playbook", playbook, "-i", f"{ip},",
           "-u", Config.VM_USER, "--private-key", key,
           "-e", f"vm_name={op.get('vm_name', '')}"]
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          timeout=900, env=env, cwd="/app")
    if proc.returncode != 0:
        tail = (proc.stdout + "\n" + proc.stderr)[-1500:]
        raise ApplicationError(
            f"Ansible (роль {role}) завершился с кодом {proc.returncode}:\n{tail}")
    summary_lines = (proc.stdout or "").strip().splitlines()
    if summary_lines:
        LOG.info("[op] run_ansible (%s): %s", role, summary_lines[-1][:100])
    return {"configured": True}


@activity.defn
@_logged
def finalize_device(params: dict) -> dict:
    ctx = params.get("ctx") or {}
    nb = _nb()
    ip_id = ctx.get("ip_id")
    iface_id = ctx.get("interface_id")
    device_id = ctx.get("device_id")
    if ip_id and iface_id:
        nb.assign_ip(ip_id, iface_id)
    if device_id and ip_id:
        nb.patch_device(device_id, {"primary_ip4": ip_id})
    return {"finalized": True}


@activity.defn
@_logged
def mark_device_active(params: dict) -> dict:
    """Переводит устройство в NetBox в статус active (после того как
    проверки пинга и сети внутри ВМ прошли успешно)."""
    ctx = params.get("ctx") or {}
    device_id = ctx.get("device_id")
    if not device_id:
        raise ApplicationError("mark_device_active: нет device_id в контексте",
                               non_retryable=True)
    _nb().patch_device(device_id, {"status": "active"})
    return {"activated": True}


@activity.defn
@_logged
def record_metrics(params: dict) -> dict:
    records = params.get("records") or []
    metrics.append_records(records)
    return {"recorded": len(records)}


@activity.defn
@_logged
def write_report(params: dict) -> dict:
    """Отчёт о развёртывании (принцип 6, стадия 8): артефакт по каждой ВМ
    — спецификация, этапы с планом/фактом, результат. /data/reports/."""
    op = params.get("op") or {}
    ctx = params.get("ctx") or {}
    stages = params.get("stages") or []
    name = op["vm_name"]
    reports = os.path.join(Config.DATA_DIR, "reports")
    os.makedirs(reports, exist_ok=True)
    ok = all(s.get("ok", True) for s in stages)
    payload = {
        "vm_name": name, "role": op.get("role"),
        "profile": {k: op.get(k) for k in
                    ("cores", "memory", "disks", "nic_model", "net_mode")},
        "ip": ctx.get("ip"), "vmid": ctx.get("vmid"),
        "device_id": ctx.get("device_id"),
        "status": "deployed" if ok else "failed",
        "stages": stages,
    }
    with open(os.path.join(reports, f"{name}.json"), "w",
              encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    lines = [f"# Отчёт развёртывания: {name}",
             f"Роль: {op.get('role')}; профиль: {payload['profile']}",
             f"IP: {ctx.get('ip')}; vmid: {ctx.get('vmid')}",
             "", "| этап | план, c | факт, c | ок |", "|---|---|---|---|"]
    for s in stages:
        lines.append(f"| {s.get('op_key', '?')} | {s.get('expected_s', '?')} "
                     f"| {s.get('actual_s', '?')} | {s.get('ok', '?')} |")
    with open(os.path.join(reports, f"{name}.md"), "w",
              encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return {"report": name}


# ========================== компенсации (saga) ============================

@activity.defn
@_logged
def remove_vm(params: dict) -> dict:
    ctx = params.get("ctx") or {}
    vmid = ctx.get("vmid")
    if vmid:
        try:
            _pve().delete_vm(vmid)
        except ProxmoxError as exc:
            # компенсация «лучшая из возможных»: ВМ могла уже не существовать
            return {"removed": False, "error": str(exc)}
    return {"removed": True}


@activity.defn
@_logged
def remove_device(params: dict) -> dict:
    ctx = params.get("ctx") or {}
    device_id = ctx.get("device_id")
    if device_id:
        try:
            _nb().delete_device(device_id)
        except NetBoxError as exc:
            return {"removed": False, "error": str(exc)}
    return {"removed": True}


@activity.defn
@_logged
def release_ip(params: dict) -> dict:
    ctx = params.get("ctx") or {}
    ip_id = ctx.get("ip_id")
    if ip_id:
        try:
            _nb().delete_ip(ip_id)
        except NetBoxError as exc:
            return {"released": False, "error": str(exc)}
    return {"released": True}


@activity.defn
@_logged
def mark_device_failed(params: dict) -> dict:
    ctx = params.get("ctx") or {}
    device_id = ctx.get("device_id")
    if device_id:
        try:
            _nb().patch_device(device_id, {"status": "failed"})
        except NetBoxError:
            pass
    return {"marked": True}


ALL = [
    check_env, allocate_ip, create_device_record, create_vm,
    wait_install, boot_from_disk, resolve_ip, verify_ping, wait_ssh,
    verify_network, run_ansible, finalize_device, mark_device_active,
    record_metrics, write_report,
    remove_vm, remove_device, release_ip, mark_device_failed,
]
