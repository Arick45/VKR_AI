"""CLI контроллера развёртывания.

Команды (внутри контейнера, см. README):
  python -m app.cli check                            — проверка стенда
  python -m app.cli seed                             — засев NetBox
  python -m app.cli deploy --vms web-01:web,db-01:db — запуск развёртывания
  python -m app.cli experiment --count 3 --role web  — серия прогонов (глава 3)
  python -m app.cli teardown --name web-01           — удаление ВМ и записей
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time

from app.config import Config
from app.netbox_client import NetBoxClient, NetBoxError
from app.proxmox_client import ProxmoxClient, ProxmoxError

ROLE_PRESETS = {
    "web": {"cores": 2, "memory": 2048, "disk": 16},
    "db": {"cores": 2, "memory": 2048, "disk": 16},
    "docker_host": {"cores": 2, "memory": 4096, "disk": 20},
    "postgres_host": {"cores": 2, "memory": 4096, "disk": 20},
}


def _slug(name: str) -> str:
    return "".join(c if c.isalnum() or c == "-" else "-"
                   for c in name.lower()).strip("-")


def _nb() -> NetBoxClient:
    return NetBoxClient(Config.NETBOX_URL, Config.NETBOX_TOKEN)


def _pve() -> ProxmoxClient:
    return ProxmoxClient(
        Config.PROXMOX_HOST, Config.PROXMOX_PORT,
        Config.PROXMOX_TOKEN_ID, Config.PROXMOX_TOKEN_VALUE,
        node=Config.NODE, storage=Config.STORAGE_VM, bridge=Config.BRIDGE)


# ============================== check ==============================

async def _check_temporal() -> None:
    from temporalio.client import Client
    client = await Client.connect(Config.TEMPORAL_ADDRESS)
    it = client.list_workflows()
    try:
        await it.__anext__()
    except StopAsyncIteration:
        pass


def cmd_check(args) -> None:
    ok = True
    print("=== Проверка стенда ===")
    print(f"NetBox: {Config.NETBOX_URL}")
    try:
        nb = _nb()
        st = nb.status()
        print(f"  версия: {st.get('netbox-version', '?')}, "
              f"аутентификация: {nb.auth_mode}")
    except NetBoxError as exc:
        ok = False
        print(f"  ОШИБКА: {exc}")
    print(f"Proxmox: https://{Config.PROXMOX_HOST}:{Config.PROXMOX_PORT} "
          f"(узел {Config.NODE})")
    try:
        pve = _pve()
        print(f"  версия: {pve.version().get('version', '?')}")
        node = pve.node_status()
        mem = node.get("memory", 0) / (1 << 30)
        print(f"  узел: {node.get('status')}, CPU {node.get('cpu', 0):.0%}, "
              f"ОЗУ {mem:.1f} ГиБ")
        st_names = [s.get("storage") for s in pve.storages()]
        print(f"  хранилища: {', '.join(str(s) for s in st_names)}")
        if Config.STORAGE_VM not in st_names:
            ok = False
            print(f"  ОШИБКА: хранилища {Config.STORAGE_VM} нет")
        bridges = [n.get("iface") for n in pve.networks()
                   if n.get("type") == "bridge"]
        print(f"  мосты: {', '.join(str(b) for b in bridges)}")
        if Config.BRIDGE not in bridges:
            ok = False
            print(f"  ОШИБКА: моста {Config.BRIDGE} нет")
    except ProxmoxError as exc:
        ok = False
        print(f"  ОШИБКА: {exc}")
    print(f"Temporal: {Config.TEMPORAL_ADDRESS}")
    try:
        asyncio.run(_check_temporal())
        print("  доступен")
    except Exception as exc:
        ok = False
        print(f"  ОШИБКА: {exc}")
    tokens = []
    for label, val in (("NetBox", Config.NETBOX_TOKEN),
                       ("Proxmox", Config.PROXMOX_TOKEN_VALUE)):
        good = bool(val) and "PASTE" not in val
        tokens.append(f"{label}: {'задан' if good else 'НЕ ЗАДАН'}")
    print("Токены:", " | ".join(tokens))
    print("Пул IP:", f"{Config.IPAM_FIRST}..{Config.IPAM_LAST} "
          f"(проверьте: не пересекается с DHCP роутера)")
    print("ИТОГ:", "OK — можно разворачивать" if ok else "ЕСТЬ ПРОБЛЕМЫ")
    sys.exit(0 if ok else 1)


# ============================== seed ===============================

def cmd_seed(args) -> None:
    nb = _nb()
    print("Засев NetBox (site, префикс, роли, тип, известные IP)...")
    site_id = nb.ensure_site(Config.SITE_NAME, _slug(Config.SITE_NAME))
    prefix_id = nb.ensure_prefix(Config.PREFIX)
    for role in ("web", "db", "docker_host", "postgres_host"):
        nb.ensure_device_role(role, role)
    mfr_id = nb.ensure_manufacturer("Lab", "lab")
    nb.ensure_device_type("vm-debian13", mfr_id)
    nb.ensure_platform("Debian 13", "debian-13")
    known = [
        (Config.CTRL_IP, "LXC: NetBox + контроллер развёртывания"),
        (Config.PROXMOX_HOST, "узел Proxmox VE"),
        (Config.GATEWAY, "шлюз"),
    ]
    for ip, desc in known:
        nb.mark_ip(ip, desc)
    print(f"Готово: site id={site_id}, prefix id={prefix_id}, "
          f"помечены: {', '.join(ip for ip, _ in known)}")


# ============================== deploy =============================

def _parse_vms(s: str) -> list:
    vms = []
    for part in s.split(","):
        part = part.strip()
        if not part:
            continue
        name, _, role = part.partition(":")
        role = (role or "web").strip()
        preset = dict(ROLE_PRESETS.get(role,
                                       {"cores": 2, "memory": 2048, "disk": 16}))
        vms.append({"vm_name": name.strip(), "role": role, **preset})
    if not vms:
        raise SystemExit("--vms пуст или задан неверно")
    return vms


async def _run_workflow(spec: dict) -> dict:
    from temporalio.client import Client
    from app.workflows import DeployInfrastructure
    client = await Client.connect(Config.TEMPORAL_ADDRESS)
    wf_id = f"deploy-{int(time.time())}"
    handle = await client.start_workflow(
        DeployInfrastructure.run, spec, id=wf_id,
        task_queue=Config.TASK_QUEUE)
    print(f"Workflow {wf_id} запущен; наблюдение: "
          f"http://{Config.CTRL_IP}:8080/workflows/{wf_id}")
    return await asyncio.wait_for(handle.result(), timeout=2400)


def _print_result(res: dict) -> None:
    print("\n=== Результат развёртывания ===")
    print(f"Статус: {res.get('status')} ({res.get('duration_s')} c)")
    if res.get("error"):
        print("Ошибка:", str(res["error"])[:600])
    plan = res.get("plan") or {}
    ps = (plan.get("p_success") or {}).get("total")
    print(f"Операций: {plan.get('n_ops')}, SLR={plan.get('slr')}, "
          f"ожидание {plan.get('expected_makespan_s')} c, P_success={ps}")
    if plan.get("p_miss"):
        print("P_miss:", plan["p_miss"])
    print(f"{'операция':28} {'E[T], c':>8} {'факт, c':>8} {'ок':>4}")
    for r in res.get("ops") or []:
        print(f"{r['op_key']:28} {r['expected_s']:>8} "
              f"{r['actual_s']:>8} {str(r['ok']):>4}")


def cmd_deploy(args) -> None:
    spec = {"vms": _parse_vms(args.vms)}
    print("Целевые ВМ:", ", ".join(f"{v['vm_name']} ({v['role']})" for v in spec["vms"]))
    res = asyncio.run(_run_workflow(spec))
    _print_result(res)
    sys.exit(0 if res.get("status") == "ok" else 1)


# ============================= experiment ===========================

def cmd_experiment(args) -> None:
    role = args.role
    preset = ROLE_PRESETS.get(role, {"cores": 2, "memory": 2048, "disk": 16})
    runs = []
    for i in range(1, args.count + 1):
        name = f"exp-{i:02d}"
        print(f"\n--- Прогон {i}/{args.count}: {name} (роль {role}) ---")
        spec = {"vms": [{"vm_name": name, "role": role, **preset}]}
        res = asyncio.run(_run_workflow(spec))
        _print_result(res)
        plan = res.get("plan") or {}
        runs.append({
            "run": i, "name": name, "status": res.get("status"),
            "duration_s": res.get("duration_s"),
            "expected_makespan_s": plan.get("expected_makespan_s"),
            "slr": plan.get("slr"),
            "p_success": (plan.get("p_success") or {}).get("total"),
        })
    out = os.path.join(Config.DATA_DIR, "experiment.json")
    os.makedirs(Config.DATA_DIR, exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(runs, f, ensure_ascii=False, indent=1)
    print(f"\n=== Эксперимент: {args.count} прогонов, результаты в {out} ===")
    print(f"{'прогон':8} {'ВМ':10} {'статус':8} {'план, c':>9} {'факт, c':>9}")
    for r in runs:
        print(f"{r['run']:<8} {r['name']:<10} {str(r['status']):<8} "
              f"{str(r['expected_makespan_s']):>9} {str(r['duration_s']):>9}")
    ok_runs = [r for r in runs if r["status"] == "ok"]
    if ok_runs:
        avg_plan = sum(r["expected_makespan_s"] or 0 for r in ok_runs) / len(ok_runs)
        avg_fact = sum(r["duration_s"] or 0 for r in ok_runs) / len(ok_runs)
        print(f"Средне: план {avg_plan:.0f} c, факт {avg_fact:.0f} c "
              f"(точность плана {100 * avg_plan / avg_fact:.0f}%)")


# ============================== teardown ============================

def cmd_teardown(args) -> None:
    name = args.name
    print(f"Удаление {name} (Proxmox + NetBox)...")
    pve = _pve()
    vm = next((v for v in pve.list_vms() if v.get("name") == name), None)
    if vm:
        pve.delete_vm(int(vm["vmid"]))
        print(f"  ВМ {vm['vmid']} удалена")
    else:
        print("  ВМ в Proxmox не найдена")
    nb = _nb()
    dev = nb.get_device(name)
    if dev:
        ip_obj = dev.get("primary_ip4") or {}
        nb.delete_device(dev["id"])
        print("  устройство NetBox удалено")
        if ip_obj.get("id"):
            nb.delete_ip(ip_obj["id"])
            print(f"  IP {ip_obj.get('address')} освобождён")
    else:
        print("  устройство в NetBox не найдено")


# ============================== main ================================

def main() -> None:
    p = argparse.ArgumentParser(description="CLI контроллера развёртывания")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("check", help="проверка стенда")

    sub.add_parser("seed", help="засев NetBox")

    d = sub.add_parser("deploy", help="запуск развёртывания")
    d.add_argument("--vms", default="web-01:web",
                   help="список name:role через запятую, напр. web-01:web,db-01:db")

    e = sub.add_parser("experiment", help="серия прогонов (глава 3)")
    e.add_argument("--count", type=int, default=3)
    e.add_argument("--role", default="web")

    t = sub.add_parser("teardown", help="удаление ВМ и записей NetBox")
    t.add_argument("--name", required=True)

    args = p.parse_args()
    {"check": cmd_check, "seed": cmd_seed, "deploy": cmd_deploy,
     "experiment": cmd_experiment, "teardown": cmd_teardown}[args.cmd](args)


if __name__ == "__main__":
    main()
