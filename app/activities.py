"""Temporal-активности контроллера: реальные операции над NetBox,
Proxmox VE и Ansible.

Каждая активность получает {"op": <params>, "ctx": <результаты зависимостей>}
и возвращает словарь. Поле precond_ok (если есть) — результат проверки
предусловия (идёт в журнал для оценки P_miss).
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import time

from temporalio import activity
from temporalio.exceptions import ApplicationError

from app import metrics
from app.config import Config
from app.netbox_client import NetBoxClient, NetBoxError
from app.proxmox_client import ProxmoxClient, ProxmoxError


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
    )


def _paths() -> tuple:
    specs = os.path.join(Config.DATA_DIR, "specs")
    signals = os.path.join(Config.DATA_DIR, "signals")
    os.makedirs(specs, exist_ok=True)
    os.makedirs(signals, exist_ok=True)
    return specs, signals


# ============================ основные операции ============================

@activity.defn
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
def allocate_ip(params: dict) -> dict:
    op = params.get("op") or {}
    nb = _nb()
    prefix_id = nb.ensure_prefix(Config.PREFIX)
    ip = nb.available_ip(prefix_id, Config.IPAM_FIRST, Config.IPAM_LAST)
    if ip is None:
        raise ApplicationError(
            f"Предусловие нарушено: в пуле {Config.IPAM_FIRST}..{Config.IPAM_LAST}"
            f" нет свободных IP (NetBox)", non_retryable=True)
    ip_id = nb.create_ip(ip, f"выделена ВМ {op.get('vm_name', '?')}")
    return {"ip": ip, "ip_id": ip_id, "precond_ok": True}


@activity.defn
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
def create_vm(params: dict) -> dict:
    op = params.get("op") or {}
    ctx = params.get("ctx") or {}
    ip = ctx.get("ip")
    if not ip:
        raise ApplicationError("create_vm: нет IP в контексте", non_retryable=True)
    pve = _pve()
    vmid = pve.next_vmid()
    append = (f"auto=true priority=critical "
              f"url=http://{Config.CTRL_IP}:{Config.CTRL_HTTP_PORT}/preseed/{vmid}.cfg")
    args = f'-kernel {Config.DI_KERNEL} -initrd {Config.DI_INITRD} -append "{append}"'
    cores = int(op.get("cores") or Config.VM_CORES)
    memory = int(op.get("memory") or Config.VM_MEMORY)
    disk = int(op.get("disk") or Config.VM_DISK)
    pve.create_vm(vmid, op["vm_name"], cores, memory, disk, args)
    specs, _ = _paths()
    with open(os.path.join(specs, f"{vmid}.json"), "w", encoding="utf-8") as f:
        json.dump({"vmid": vmid, "name": op["vm_name"], "ip": ip,
                   "netmask": Config.NETMASK, "gateway": Config.GATEWAY,
                   "dns": Config.DNS}, f)
    pve.start_vm(vmid)
    return {"vmid": vmid, "precond_ok": True}


@activity.defn
def wait_install(params: dict) -> dict:
    """Ожидает сигнал boot2disk от debian-installer, затем переводит
    ВМ на загрузку с диска (снимает qemu args)."""
    ctx = params.get("ctx") or {}
    vmid = ctx.get("vmid")
    if not vmid:
        raise ApplicationError("wait_install: нет vmid в контексте",
                               non_retryable=True)
    _, signals = _paths()
    signal = os.path.join(signals, f"boot2disk-{vmid}")
    deadline = time.monotonic() + 1800
    while time.monotonic() < deadline:
        try:
            activity.heartbeat()
        except Exception:
            pass
        if os.path.exists(signal):
            break
        time.sleep(5)
    else:
        raise ApplicationError(
            f"Установка не завершилась: сигнал boot2disk не получен за 1800 с "
            f"(vmid {vmid}). Смотрите docker compose logs controller и "
            f"qm config {vmid}", non_retryable=True)
    pve = _pve()
    pve.stop_vm(vmid)          # d-i завершил установку (late_command уже отработал)
    pve.clear_boot_args(vmid)  # следующая загрузка — с scsi0
    if os.path.exists(signal):
        os.remove(signal)
    pve.start_vm(vmid)
    pve.wait_status(vmid, "running", 300)
    return {"installed": True}


@activity.defn
def wait_ssh(params: dict) -> dict:
    ctx = params.get("ctx") or {}
    ip = ctx.get("ip")
    if not ip:
        raise ApplicationError("wait_ssh: нет ip в контексте", non_retryable=True)
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        try:
            activity.heartbeat()
        except Exception:
            pass
        try:
            with socket.create_connection((ip, 22), timeout=5):
                return {"ssh_ready": True}
        except OSError:
            time.sleep(5)
    raise ApplicationError(f"SSH на {ip}:22 не поднялся за 600 с",
                           non_retryable=True)


@activity.defn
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
    return {"configured": True}


@activity.defn
def finalize_device(params: dict) -> dict:
    ctx = params.get("ctx") or {}
    nb = _nb()
    ip_id = ctx.get("ip_id")
    iface_id = ctx.get("interface_id")
    device_id = ctx.get("device_id")
    if ip_id and iface_id:
        nb.assign_ip(ip_id, iface_id)
    if device_id and ip_id:
        nb.patch_device(device_id, {"primary_ip4": ip_id, "status": "active"})
    return {"finalized": True}


@activity.defn
def record_metrics(params: dict) -> dict:
    records = params.get("records") or []
    metrics.append_records(records)
    return {"recorded": len(records)}


# ========================== компенсации (saga) ============================

@activity.defn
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
    wait_install, wait_ssh, run_ansible, finalize_device, record_metrics,
    remove_vm, remove_device, release_ip, mark_device_failed,
]
