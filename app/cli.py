"""CLI контроллера развёртывания.

Команды (внутри контейнера, см. README):
  python -m app.cli check                            — проверка стенда
  python -m app.cli seed                             — засев NetBox
  python -m app.cli deploy --vms web-01:web,db-01:db — запуск развёртывания
  python -m app.cli deploy --vms web-01:web --mode fixed — базовый сценарий
  python -m app.cli experiment --count 3 --role web  — серия прогонов (глава 3),
                                                       по умолчанию ПАРАЛЛЕЛЬНО
  python -m app.cli experiment --count 3 --role web --serial — по очереди
  python -m app.cli experiment --count 3 --compare   — adaptive против fixed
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
from app.spec import ROLE_PRESETS, normalize_spec, SpecError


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
        root_password=Config.PROXMOX_ROOT_PASSWORD)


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
        mem = node.get("memory", {}).get("total", 0) / (1 << 30)
        print(f"  узел {Config.NODE}: доступен, CPU {node.get('cpu', 0):.0%}, "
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
    if Config.PROXMOX_ROOT_PASSWORD:
        print("root@pam (для args): пароль задан")
    else:
        ok = False
        print("root@pam (для args): ПАРОЛЬ НЕ ЗАДАН — создание ВМ упадёт")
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
        role = (role or "web").strip().lower().replace("-", "_")
        preset = dict(ROLE_PRESETS.get(role, ROLE_PRESETS["web"]))
        vms.append({"vm_name": name.strip(), "role": role, **preset})
    if not vms:
        raise SystemExit("--vms пуст или задан неверно")
    try:
        return normalize_spec({"vms": vms})["vms"]
    except SpecError as exc:
        raise SystemExit(f"Спецификация некорректна: {exc}")


async def _watch_progress(handle, result_task, label: str = "") -> None:
    """Живой прогресс в консоли: события активностей workflow + подсказки,
    если worker не подхватывает. Ошибки НЕ глотаются — печатаются."""
    from temporalio.api.enums.v1 import EventType as Et
    pfx = f"[{label}] " if label else ""
    names, vms, started, seen = {}, {}, {}, 0
    last_ev = time.monotonic()
    while not result_task.done():
        try:
            history = await handle.fetch_history()
        except Exception as exc:
            print(f"{pfx} наблюдатель: история недоступна ({exc})", flush=True)
            await asyncio.sleep(3)
            continue
        new_events = history.events[seen:]
        for ev in new_events:
            et = ev.event_type
            if et == Et.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED:
                a = ev.activity_task_scheduled_attributes
                names[ev.event_id] = a.activity_type.name
                try:
                    data = a.input.payloads[0].data.decode("utf-8")
                    vms[ev.event_id] = (json.loads(data).get("op") or {}
                                        ).get("vm_name", "")
                except Exception:
                    vms[ev.event_id] = ""
            elif et == Et.EVENT_TYPE_ACTIVITY_TASK_STARTED:
                a = ev.activity_task_started_attributes
                started[ev.event_id] = ev.event_time.ToDatetime()
                name = names.get(a.scheduled_event_id, "?")
                vm = vms.get(a.scheduled_event_id, "")
                att = getattr(a, "attempt", 1)
                suffix = f" (попытка {att})" if att and att > 1 else ""
                tag = f" [{vm}]" if vm else ""
                print(f"{pfx}-> {name}{tag}{suffix}", flush=True)
            elif et == Et.EVENT_TYPE_ACTIVITY_TASK_COMPLETED:
                a = ev.activity_task_completed_attributes
                name = names.get(a.scheduled_event_id, "?")
                vm = vms.get(a.scheduled_event_id, "")
                t0 = started.get(a.started_event_id)
                dt = (f"{(ev.event_time.ToDatetime() - t0).total_seconds():.1f} c"
                      if t0 else "?")
                tag = f" [{vm}]" if vm else ""
                print(f"{pfx}OK {name}{tag}: готово за {dt}", flush=True)
            elif et == Et.EVENT_TYPE_ACTIVITY_TASK_FAILED:
                a = ev.activity_task_failed_attributes
                name = names.get(a.scheduled_event_id, "?")
                vm = vms.get(a.scheduled_event_id, "")
                msg = (a.failure.message or "")[:120]
                tag = f" [{vm}]" if vm else ""
                print(f"{pfx}FAIL {name}{tag}: {msg}", flush=True)
            elif et == Et.EVENT_TYPE_WORKFLOW_TASK_FAILED:
                a = ev.workflow_task_failed_attributes
                msg = ((a.failure.message if a.failure else "") or "")[:200]
                print(f"{pfx}ОШИБКА workflow-кода: {msg}", flush=True)
        if new_events:
            seen = len(history.events)
            last_ev = time.monotonic()
        idle = time.monotonic() - last_ev
        if idle > 20:
            started_any = any(
                e.event_type == Et.EVENT_TYPE_ACTIVITY_TASK_STARTED
                for e in history.events)
            if not started_any:
                print(f"{pfx}!! событий нет уже {int(idle)} c: worker не "
                      f"подхватывает workflow. Проверьте: docker compose "
                      f"logs -f controller (строка 'Worker запущен')",
                      flush=True)
            else:
                print(f"{pfx}... тишина {int(idle)} c: операция ещё "
                      f"выполняется (wait_install может идти до 30 мин)",
                      flush=True)
            last_ev = time.monotonic()
        await asyncio.sleep(3)


async def _start_workflow(client, spec: dict, label: str):
    """Запуск workflow: уникальный id + memo (виден в списке Temporal UI)."""
    from app.workflows import DeployInfrastructure
    wf_id = f"deploy-{label}-{int(time.time() * 1000)}"
    memo = {"vms": ", ".join(v["vm_name"] for v in spec.get("vms", [])),
            "run": label}
    handle = await client.start_workflow(
        DeployInfrastructure.run, spec, id=wf_id,
        task_queue=Config.TASK_QUEUE, memo=memo)
    print(f"[{label}] Workflow {wf_id} запущен; в UI: "
          f"http://{Config.CTRL_IP}:8080/namespaces/default/workflows/"
          f"{wf_id}/history", flush=True)
    return handle


async def _await_result(handle, label: str) -> dict:
    result_task = asyncio.create_task(
        asyncio.wait_for(handle.result(), timeout=3600))
    watcher = asyncio.create_task(_watch_progress(handle, result_task, label))
    try:
        return await result_task
    finally:
        watcher.cancel()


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
    from temporalio.client import Client
    spec = {"mode": getattr(args, "mode", "adaptive") or "adaptive",
            "vms": _parse_vms(args.vms)}
    vms = spec["vms"]
    print("Целевые ВМ: ", ", ".join(f"{v['vm_name']} ({v['role']})" for v in vms))
    print(f"Режим: {spec['mode']}" +
          (" — базовый сценарий без адаптации (глава 3)"
           if spec["mode"] == "fixed" else
           " — параллельные волны по DAG + безопасные повторы"))
    label = vms[0]["vm_name"] if len(vms) == 1 else f"batch{len(vms)}"

    async def _go():
        client = await Client.connect(Config.TEMPORAL_ADDRESS)
        handle = await _start_workflow(client, spec, label)
        return await _await_result(handle, label)

    res = asyncio.run(_go())
    _print_result(res)
    sys.exit(0 if res.get("status") == "ok" else 1)


# ============================= experiment ===========================

def _exp_spec(i: int, role: str, preset: dict, mode: str = "adaptive",
              tag: str = "") -> tuple:
    name = f"exp{'-' + tag if tag else ''}-{i:02d}"
    print(f"[{name}] Прогон {i} запускается (роль {role}, режим {mode})",
          flush=True)
    return name, {"mode": mode, "vms": [{"vm_name": name, "role": role,
                                         **preset}]}


async def _run_experiment_parallel(role: str, preset: dict, count: int,
                                   mode: str = "adaptive") -> list:
    """Все прогоны запускаются одновременно: N workflow -> N ВМ параллельно."""
    from temporalio.client import Client
    client = await Client.connect(Config.TEMPORAL_ADDRESS)
    handles = []
    for i in range(1, count + 1):
        name, spec = _exp_spec(i, role, preset, mode)
        handles.append((i, name, await _start_workflow(client, spec, name)))
    print(f"\n=== {count} workflow запущены ОДНОВРЕМЕННО; "
          f"ВМ разворачиваются параллельно ===", flush=True)
    outs = await asyncio.gather(
        *[_await_result(h, name) for _, name, h in handles],
        return_exceptions=True)
    results = []
    for (i, name, _), out in zip(handles, outs):
        if isinstance(out, BaseException):
            print(f"[{name}] СБОЙ workflow: {str(out)[:300]}", flush=True)
            results.append({"run": i, "name": name, "status": "failed",
                            "duration_s": None,
                            "expected_makespan_s": None, "slr": None,
                            "p_success": None, "error": str(out)[:300]})
        else:
            results.append({"run": i, "name": name, "res": out})
    return results


def cmd_experiment(args) -> None:
    role = args.role
    preset = dict(ROLE_PRESETS.get(role, ROLE_PRESETS["web"]))
    mode = args.mode
    runs = []

    def _record(i, name, res):
        plan = res.get("plan") or {}
        return {
            "run": i, "name": name, "mode": res.get("mode", mode),
            "status": res.get("status"),
            "duration_s": res.get("duration_s"),
            "expected_makespan_s": plan.get("expected_makespan_s"),
            "slr": plan.get("slr"),
            "p_success": (plan.get("p_success") or {}).get("total"),
        }

    if args.compare:
        # Сравнение метода с базовым сценарием (глава 3): adaptive и fixed
        for m, tag in ((mode, None), ("fixed", "fx")):
            for i in range(1, args.count + 1):
                name, spec = _exp_spec(i, role, preset, m, tag or "")
                res = asyncio.run(_serial_run(spec, name))
                _print_result(res)
                runs.append(_record(i, name, res))
    elif args.serial or args.count == 1:
        for i in range(1, args.count + 1):
            name, spec = _exp_spec(i, role, preset, mode)
            res = asyncio.run(_serial_run(spec, name))
            _print_result(res)
            runs.append(_record(i, name, res))
    else:
        outs = asyncio.run(_run_experiment_parallel(role, preset, args.count,
                                                   mode))
        for item in outs:
            if "res" not in item:
                item["mode"] = mode
                runs.append(item)
                continue
            res = item["res"]
            _print_result(res)
            runs.append(_record(item["run"], item["name"], res))

    out = os.path.join(Config.DATA_DIR, "experiment.json")
    os.makedirs(Config.DATA_DIR, exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(runs, f, ensure_ascii=False, indent=1)
    label = ("сравнение adaptive/fixed" if args.compare else
             "параллельно" if not args.serial and args.count > 1 else
             "по очереди")
    print(f"\n=== Эксперимент: {args.count} прогонов ({label}), "
          f"результаты в {out} ===")
    print(f"{'прогон':8} {'ВМ':14} {'режим':10} {'статус':8} {'план, c':>9} {'факт, c':>9}")
    for r in runs:
        print(f"{r['run']:<8} {r['name']:<14} {str(r.get('mode')):<10} "
              f"{str(r['status']):<8} {str(r['expected_makespan_s']):>9} "
              f"{str(r['duration_s']):>9}")
    for m in ("adaptive", "fixed"):
        ok_runs = [r for r in runs if r["status"] == "ok"
                   and r.get("mode") == m]
        if ok_runs:
            avg_fact = sum(r["duration_s"] or 0 for r in ok_runs) / len(ok_runs)
            succ = len(ok_runs) / len([r for r in runs
                                       if r.get("mode") == m])
            print(f"[{m}] успешных {succ:.0%}, средний факт {avg_fact:.0f} c "
                  f"({len(ok_runs)} прогона)")
    if args.compare:
        a = [r["duration_s"] for r in runs
             if r["status"] == "ok" and r.get("mode") == "adaptive"]
        fx = [r["duration_s"] for r in runs
              if r["status"] == "ok" and r.get("mode") == "fixed"]
        if a and fx:
            ratio = (sum(fx) / len(fx)) / (sum(a) / len(a))
            print(f"Ускорение метода против базового сценария: {ratio:.2f}x")


async def _serial_run(spec: dict, label: str) -> dict:
    from temporalio.client import Client
    client = await Client.connect(Config.TEMPORAL_ADDRESS)
    handle = await _start_workflow(client, spec, label)
    return await _await_result(handle, label)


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
    # Сначала освобождаем IP. У статической ВМ primary_ip4 может быть пуст,
    # но адрес всё равно помечен контроллером в description.
    released = nb.delete_deployment_ips(name, Config.PREFIX)
    for address in released:
        print(f"  IP {address} освобождён")
    dev = nb.get_device(name)
    if dev:
        nb.delete_device(dev["id"])
        print("  устройство NetBox удалено")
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
    d.add_argument("--mode", choices=["adaptive", "fixed"], default="adaptive",
                   help="adaptive — план+волны+повторы; fixed — базовый сценарий")

    e = sub.add_parser("experiment", help="серия прогонов (глава 3)")
    e.add_argument("--count", type=int, default=3)
    e.add_argument("--role", default="web")
    e.add_argument("--mode", choices=["adaptive", "fixed"], default="adaptive")
    e.add_argument("--compare", action="store_true",
                   help="прогнать оба режима и сравнить (adaptive vs fixed)")
    e.add_argument("--serial", action="store_true",
                   help="прогоны по очереди (по умолчанию — параллельно)")

    t = sub.add_parser("teardown", help="удаление ВМ и записей NetBox")
    t.add_argument("--name", required=True)

    args = p.parse_args()
    {"check": cmd_check, "seed": cmd_seed, "deploy": cmd_deploy,
     "experiment": cmd_experiment, "teardown": cmd_teardown}[args.cmd](args)


if __name__ == "__main__":
    main()
