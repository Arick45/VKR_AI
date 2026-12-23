"""Адаптивный планировщик развёртывания (глава 2 ВКР).

План — DAG операций. Упорядочивание — жадное списочное планирование по
восходящим рангам (upward rank, HEFT/SLR; Топчуоглу и др., 2002):

    rank(v) = w(v) + max_{u in succ(v)} rank(u),

Стоимость коммуникации c(v, u) = 0: исполнитель один (worker-процесс
Temporal). w(v) = E[T_i] — ожидаемая длительность операции.
SLR расписания = оценка makespan / длина критического пути.

Адаптивность: параметры tau_i и p_i уточняются журналом фактических
наблюдений metrics.json (EMA длительности, частота сбоёв, покрытие
предусловий), передаваемым в stats.
"""
from __future__ import annotations

import networkx as nx

from app.operations import Operation, p_miss, p_success

# (tau, p) по умолчанию; уточняются журналом наблюдений (адаптивность)
OP_DEFAULTS = {
    "check_env": (8, 0.02),
    "allocate_ip": (15, 0.02),
    "create_device_record": (20, 0.03),
    "create_vm": (45, 0.05),
    "wait_install": (420, 0.08),
    "boot_from_disk": (35, 0.03),
    "resolve_ip": (60, 0.05),
    "verify_ping": (12, 0.02),
    "wait_ssh": (90, 0.04),
    "verify_network": (30, 0.04),
    "run_ansible": (180, 0.05),
    "finalize_device": (15, 0.02),
    "mark_device_active": (12, 0.01),
    "write_report": (5, 0.01),
}

MU_REPAIR = 1.0 / 300.0  # интенсивность восстановления, 1/с (5 мин)


class Plan:
    def __init__(self, ops: dict, order: list, ranks: dict):
        self.ops = ops
        self.order = order
        self.ranks = ranks

    @property
    def expected_makespan(self) -> float:
        return sum(self.ops[k].expected_duration() for k in self.order)

    @property
    def slr(self) -> float:
        """Schedule Length Ratio = makespan / критический путь (>= 1)."""
        cp = max(self.ranks.values()) if self.ranks else 0.0
        return self.expected_makespan / cp if cp > 0 else 1.0

    def p_success_per_op(self) -> dict:
        out = {}
        for k in self.order:
            op = self.ops[k]
            t = op.expected_duration()
            lam = op.p / t if t > 0 else 0.0
            out[k] = round(p_success(lam, MU_REPAIR, t), 4)
        return out

    def p_success_total(self) -> float:
        prod = 1.0
        for v in self.p_success_per_op().values():
            prod *= v
        return round(prod, 4)

    def summary(self) -> dict:
        return {
            "order": list(self.order),
            "ranks": {k: round(self.ranks[k], 1) for k in self.order},
            "expected_makespan_s": round(self.expected_makespan, 1),
            "slr": round(self.slr, 3),
            "p_success": {"total": self.p_success_total(),
                          "per_op": self.p_success_per_op()},
            "p_miss": {k: round(p_miss(self.ops[k].coverage), 4)
                       for k in self.order
                       if self.ops[k].coverage is not None},
            "weights": self.weights(),
            "n_ops": len(self.order),
        }

    def weights(self) -> dict:
        """omega_i = E[T_i] / sum(E[T]) — веса этапов «шкалы прогресса»
        (слайд 10, формула 2 презентации)."""
        total = self.expected_makespan
        if total <= 0:
            return {k: 0.0 for k in self.order}
        return {k: round(self.ops[k].expected_duration() / total, 4)
                for k in self.order}

    def amdahl(self) -> dict:
        """Закон Амдала (слайд 11): доля параллелизма f и S(N) для N ВМ.

        f = (работа, распараллеливаемая по ВМ) / общая работа: всё, кроме
        serial-этапов (env.check), делится на N независимых цепочек.
        """
        serial = sum(self.ops[k].expected_duration() for k in self.order
                     if self.ops[k].activity == "check_env")
        total = self.expected_makespan
        f = (total - serial) / total if total > 0 else 0.0
        n = sum(1 for k in self.order if k.endswith(".ip"))  # число ВМ
        sn = 1.0 / ((1.0 - f) + f / n) if n > 0 else 1.0
        return {"f": round(f, 4), "n": n, "S(N)": round(sn, 2)}


def _dag(ops: dict) -> nx.DiGraph:
    g = nx.DiGraph()
    for k in ops:
        g.add_node(k)
    for k, op in ops.items():
        for d in op.depends_on:
            g.add_edge(d, k)
    if not nx.is_directed_acyclic_graph(g):
        raise ValueError("Цикл в DAG операций")
    return g


def _topo_order(ops: dict) -> list:
    return list(nx.topological_sort(_dag(ops)))


def _upward_ranks(ops: dict) -> dict:
    """rank(v) = w(v) + max rank(u) по преемникам (обратный topo-проход)."""
    g = _dag(ops)
    ranks: dict = {}
    for k in reversed(list(nx.topological_sort(g))):
        w = ops[k].expected_duration()
        ranks[k] = w + max((ranks[u] for u in g.successors(k)),
                          default=0.0)
    return ranks


def _order_by_rank(ops: dict) -> list:
    ranks = _upward_ranks(ops)
    done, order = set(), []
    remaining = set(ops)
    while remaining:
        ready = [k for k in remaining
                 if all(d in done for d in ops[k].depends_on)]
        if not ready:
            raise ValueError("Цикл в DAG операций")
        k = sorted(ready, key=lambda x: (-ranks[x], x))[0]
        order.append(k)
        done.add(k)
        remaining.remove(k)
    return order


def _op(key: str, activity: str, params: dict, deps: list,
        comp: str | None = None, precond: str = "") -> Operation:
    d_tau, d_p = OP_DEFAULTS.get(activity, (60, 0.05))
    return Operation(key=key, name=key, activity=activity, params=params,
                     compensation=comp, depends_on=list(deps),
                     tau=d_tau, p=d_p, precond=precond)


def build_plan(spec: dict, stats: dict) -> Plan:
    """Строит план развёртывания (валидация спецификации — app/spec.py).

    spec:  {"mode": "adaptive|fixed",
            "vms": [{"vm_name", "role", "cores", "memory",
                     "disks": [{"size_gb", "bus"}], "nic_model",
                     "net_mode"}, ...]}
    stats: {"ops": {"<activity>": {"p", "tau", "coverage"}}} из metrics.json.
    """
    from app import spec as spec_mod
    spec = spec_mod.normalize_spec(spec)
    st = (stats or {}).get("ops") or {}
    ops: dict = {}

    def add(op: Operation):
        s = st.get(op.activity)
        if s:
            if s.get("tau"):
                op.tau = s["tau"]
            if s.get("p") is not None:
                op.p = s["p"]
            if s.get("coverage") is not None:
                op.coverage = s["coverage"]
        ops[op.key] = op

    add(_op("env.check", "check_env", {}, [],
            precond="netbox+proxmox_ready"))

    for vm in spec.get("vms", []):
        name, role = vm["vm_name"], vm["role"]
        net_mode = vm.get("net_mode", "static")
        add(_op(f"{name}.ip", "allocate_ip",
                {"vm_name": name, "role": role, "net_mode": net_mode},
                ["env.check"],
                comp="release_ip", precond="ipam_pool_not_empty"))
        add(_op(f"{name}.record", "create_device_record",
                {"vm_name": name, "role": role}, [f"{name}.ip"],
                comp="remove_device"))
        add(_op(f"{name}.vm", "create_vm",
                {"vm_name": name, "role": role, "net_mode": net_mode,
                 "cores": vm.get("cores"), "memory": vm.get("memory"),
                 "disks": vm.get("disks"),
                 "nic_model": vm.get("nic_model")},
                [f"{name}.ip", f"{name}.record"],
                comp="remove_vm", precond="vmid_and_storage_free"))
        add(_op(f"{name}.install", "wait_install",
                {"vm_name": name}, [f"{name}.vm"], comp="remove_vm",
                precond="boot2disk_signal_expected"))
        add(_op(f"{name}.boot", "boot_from_disk",
                {"vm_name": name}, [f"{name}.install"], comp="remove_vm"))
        if net_mode == "dhcp":
            add(_op(f"{name}.resolve", "resolve_ip",
                    {"vm_name": name}, [f"{name}.boot"], comp="remove_vm",
                    precond="report_ip_expected"))
            after = f"{name}.resolve"
        else:
            after = f"{name}.boot"
        add(_op(f"{name}.ping", "verify_ping",
                {"vm_name": name}, [after]))
        add(_op(f"{name}.ssh", "wait_ssh",
                {"vm_name": name}, [f"{name}.ping"]))
        add(_op(f"{name}.netcheck", "verify_network",
                {"vm_name": name}, [f"{name}.ssh"]))
        add(_op(f"{name}.configure", "run_ansible",
                {"vm_name": name, "role": role}, [f"{name}.netcheck"]))
        add(_op(f"{name}.finalize", "finalize_device",
                {"vm_name": name}, [f"{name}.configure"],
                comp="mark_device_failed"))
        add(_op(f"{name}.activate", "mark_device_active",
                {"vm_name": name}, [f"{name}.finalize"]))
        # отчёт о развёртывании пишется самим workflow по завершении
        # (app/workflows.py, шаг 5): у него есть журнал всех этапов

    order = _order_by_rank(ops)
    ranks = _upward_ranks(ops)
    return Plan(ops, order, ranks)
