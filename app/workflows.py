"""Temporal-workflow развёртывания: адаптивный план + saga-компенсации.

При сбое любой операции выполняются компенсации уже выполненных операций
в обратном порядке (rollback паттерна saga) — развёртывание не оставляет
«полусобранных» сущностей в NetBox и Proxmox.
"""
from datetime import timedelta

from temporalio import workflow
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
    from app import activities, planner

TIMEOUTS = {
    "check_env": 120,
    "allocate_ip": 120,
    "create_device_record": 240,
    "create_vm": 300,
    "wait_install": 1800,
    "wait_ssh": 600,
    "run_ansible": 1200,
    "finalize_device": 120,
    "record_metrics": 120,
}
COMP_TIMEOUT = 300

ACTIVITY_MAP = {
    "check_env": activities.check_env,
    "allocate_ip": activities.allocate_ip,
    "create_device_record": activities.create_device_record,
    "create_vm": activities.create_vm,
    "wait_install": activities.wait_install,
    "wait_ssh": activities.wait_ssh,
    "run_ansible": activities.run_ansible,
    "finalize_device": activities.finalize_device,
    "record_metrics": activities.record_metrics,
    "remove_vm": activities.remove_vm,
    "remove_device": activities.remove_device,
    "release_ip": activities.release_ip,
    "mark_device_failed": activities.mark_device_failed,
}


def _record(op, t0, ok: bool, precond_ok):
    return {
        "op_type": op.activity,
        "op_key": op.key,
        "expected_s": round(op.expected_duration(), 1),
        "actual_s": round((workflow.now() - t0).total_seconds(), 1),
        "ok": ok,
        "precond_ok": precond_ok,
    }


@workflow.defn
class DeployInfrastructure:
    @workflow.run
    async def run(self, spec: dict) -> dict:
        started = workflow.now()

        # 1. Проверка предусловий + статистика для планировщика
        env = await workflow.execute_activity(
            activities.check_env, {"op": {}, "ctx": {}},
            start_to_close_timeout=timedelta(seconds=TIMEOUTS["check_env"]))

        # 2. Построение плана (SLR-упорядочивание, формулы E[T], P_success, P_miss)
        plan = planner.build_plan(spec, (env or {}).get("stats") or {})
        workflow.logger.info("План: %s", plan.summary())

        results: dict = {}
        executed: list = []
        records: list = []
        status, error = "ok", None

        # 3. Выполнение плана (жадное списочное расписание)
        try:
            for key in plan.order:
                op = plan.ops[key]
                ctx: dict = {}
                for dep in op.depends_on:
                    ctx.update(results.get(dep) or {})
                t0 = workflow.now()
                try:
                    res = await workflow.execute_activity(
                        ACTIVITY_MAP[op.activity],
                        {"op": op.params, "ctx": ctx},
                        start_to_close_timeout=timedelta(
                            seconds=TIMEOUTS.get(op.activity, 600)))
                except ActivityError as exc:
                    records.append(_record(op, t0, False, None))
                    raise
                results[key] = res or {}
                executed.append(op)
                records.append(_record(op, t0, True, (res or {}).get("precond_ok")))

        # 4. Saga-откат: компенсации в обратном порядке
        except (ActivityError, ApplicationError) as exc:
            status, error = "failed", str(exc)
            workflow.logger.error("Сбой операции (%s): запускаю компенсации", error)
            for op in reversed(executed):
                if not op.compensation:
                    continue
                ctx = {}
                for dep in op.depends_on:
                    ctx.update(results.get(dep) or {})
                ctx.update(results.get(op.key) or {})
                try:
                    await workflow.execute_activity(
                        ACTIVITY_MAP[op.compensation],
                        {"op": op.params, "ctx": ctx},
                        start_to_close_timeout=timedelta(seconds=COMP_TIMEOUT))
                    workflow.logger.info("Компенсация %s выполнена", op.compensation)
                except ActivityError as cexc:
                    workflow.logger.warning("Компенсация %s не удалась: %s",
                                            op.compensation, str(cexc))

        # 5. Журнал наблюдений (фактические длительности -> адаптивность)
        finished = workflow.now()
        duration = (finished - started).total_seconds()
        try:
            await workflow.execute_activity(
                activities.record_metrics,
                {"records": records, "status": status, "spec": spec,
                 "duration_s": round(duration, 1), "plan": plan.summary()},
                start_to_close_timeout=timedelta(seconds=TIMEOUTS["record_metrics"]))
        except ActivityError:
            pass

        return {
            "status": status,
            "error": error,
            "duration_s": round(duration, 1),
            "plan": plan.summary(),
            "ops": records,
        }
