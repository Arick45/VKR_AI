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

from app.operations import Operation, p_miss, p_success

# (tau, p) по умолчанию; уточняются журналом наблюдений (адаптивность)
OP_DEFAULTS = {
    "check_env": (8, 0.02),
    "allocate_ip": (15, 0.02),
    "create_device_record": (20, 0.03),
    "create_vm": (45, 0.05),
    "wait_install": (420, 0.08),
    "wait_ssh": (90, 0.04),
    "run_ansible": (180, 0.05),
    "finalize_device": (15, 0.02),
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
            "n_ops": len(self.order),
        }


def _topo_order(ops: dict) -> list:
    indeg = {k: 0 for k in ops}
    succ = {k: [] for k in ops}
    for k, op in ops.items():
        for d in op.depends_on:
            succ[d].append(k)
            indeg[k] += 1
    ready = [k for k in ops if indeg[k] == 0]
    order = []
    while ready:
        k = ready.pop(0)
        order.append(k)
        for s in succ[k]:
            indeg[s] -= 1
            if indeg[s] == 0:
                ready.append(s)
    if len(order) != len(ops):
        raise ValueError("Цикл в DAG операций")
    return order


def _upward_ranks(ops: dict) -> dict:
    """rank(v) = w(v) + max rank(u) по преемникам (обратный topo-проход)."""
    order = _topo_order(ops)
    ranks: dict = {}
    for k in reversed(order):
        succs = [u for u, op in ops.items() if k in op.depends_on]
        w = ops[k].expected_duration()
        ranks[k] = w + max((ranks[u] for u in succs), default=0.0)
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
    """Строит план развёртывания.

    spec:  {"vms": [{"vm_name", "role", "cores", "memory", "disk"}, ...]}
    stats: {"ops": {"<activity>": {"p", "tau", "coverage"}}} из metrics.json.
    """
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
        add(_op(f"{name}.ip", "allocate_ip",
                {"vm_name": name, "role": role}, ["env.check"],
                comp="release_ip", precond="ipam_pool_not_empty"))
        add(_op(f"{name}.record", "create_device_record",
                {"vm_name": name, "role": role}, [f"{name}.ip"],
                comp="remove_device"))
        add(_op(f"{name}.vm", "create_vm",
                {"vm_name": name, "role": role,
                 "cores": vm.get("cores"), "memory": vm.get("memory"),
                 "disk": vm.get("disk")},
                [f"{name}.ip", f"{name}.record"],
                comp="remove_vm", precond="vmid_and_storage_free"))
        add(_op(f"{name}.install", "wait_install",
                {"vm_name": name}, [f"{name}.vm"], comp="remove_vm"))
        add(_op(f"{name}.ssh", "wait_ssh",
                {"vm_name": name}, [f"{name}.install"]))
        add(_op(f"{name}.configure", "run_ansible",
                {"vm_name": name, "role": role}, [f"{name}.ssh"]))
        add(_op(f"{name}.finalize", "finalize_device",
                {"vm_name": name}, [f"{name}.configure"],
                comp="mark_device_failed"))

    order = _order_by_rank(ops)
    ranks = _upward_ranks(ops)
    return Plan(ops, order, ranks)
