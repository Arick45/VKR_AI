"""Temporal-workflow развёртывания: адаптивный план + saga-компенсации +
параллельное выполнение независимых операций (волновой fan-out по DAG).

Два режима (слайд 10 — экспериментальная оценка):
  adaptive (по умолчанию) — план по рангам, параллельные волны,
    безопасные повторы (RetryPolicy до 3 попыток) для временных сбоев;
  fixed (базовый сценарий) — жёсткая последовательная цепочка шагов без
    адаптации и повторов: с ней сравниваются метрики метода (глава 3).

При сбое любой операции выполняются компенсации уже выполненных операций
в обратном порядке (rollback паттерна saga).
"""
import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
    from app import activities, planner

TIMEOUTS = {
    "check_env": 120,
    "allocate_ip": 120,
    "create_device_record": 240,
    "create_vm": 300,
    # start_to_close чуть больше внутреннего лимита (1200 c на сигнал +
    # до 180 c на выключение ВМ + запас): тогда при просрочке срабатывает
    # понятная ошибка лимита этапа, а не безлимитный повтор активности.
    "wait_install": 1500,       # этап установки ОС — не дольше 20 минут
    "boot_from_disk": 600,
    "resolve_ip": 240,
    "verify_ping": 360,
    "wait_ssh": 720,            # внутренний лимит 600 c + запас
    "verify_network": 300,
    "run_ansible": 1200,
    "finalize_device": 120,
    "mark_device_active": 120,
    "record_metrics": 120,
    "write_report": 120,
}
COMP_TIMEOUT = 300

# Временные сбои (слайд 10: «временный сбой команды»): безопасный повтор.
# Детерминированные ошибки (non_retryable) повторами не лечатся — saga.
TRANSIENT = {"boot_from_disk", "resolve_ip", "verify_ping", "wait_ssh",
             "verify_network", "run_ansible"}
RETRY_3 = RetryPolicy(maximum_attempts=3)
NO_RETRY = RetryPolicy(maximum_attempts=1)

ACTIVITY_MAP = {
    "check_env": activities.check_env,
    "allocate_ip": activities.allocate_ip,
    "create_device_record": activities.create_device_record,
    "create_vm": activities.create_vm,
    "wait_install": activities.wait_install,
    "boot_from_disk": activities.boot_from_disk,
    "resolve_ip": activities.resolve_ip,
    "verify_ping": activities.verify_ping,
    "wait_ssh": activities.wait_ssh,
    "verify_network": activities.verify_network,
    "run_ansible": activities.run_ansible,
    "finalize_device": activities.finalize_device,
    "mark_device_active": activities.mark_device_active,
    "record_metrics": activities.record_metrics,
    "write_report": activities.write_report,
    "remove_vm": activities.remove_vm,
    "remove_device": activities.remove_device,
    "release_ip": activities.release_ip,
    "mark_device_failed": activities.mark_device_failed,
}


def _record(op, actual_s: float, ok: bool, precond_ok):
    return {
        "op_type": op.activity,
        "op_key": op.key,
        "expected_s": round(op.expected_duration(), 1),
        "actual_s": round(actual_s, 1),
        "ok": ok,
        "precond_ok": precond_ok,
    }


@workflow.defn
class DeployInfrastructure:
    @workflow.run
    async def run(self, spec: dict) -> dict:
        started = workflow.now()
        fixed_mode = spec.get("mode") == "fixed"

        # 1. Проверка предусловий + статистика для планировщика
        env = await workflow.execute_activity(
            activities.check_env, {"op": {}, "ctx": {}},
            start_to_close_timeout=timedelta(seconds=TIMEOUTS["check_env"]))

        # 2. Построение плана (SLR-упорядочивание, формулы E[T], P_success, P_miss)
        plan = planner.build_plan(spec, (env or {}).get("stats") or {})
        workflow.logger.info("План: %s", plan.summary())
        workflow.logger.info("Режим: %s", "fixed (базовый сценарий)"
                             if fixed_mode else "adaptive (параллельные волны)")

        results: dict = {}
        executed: list = []
        records: list = []
        status, error = "ok", None

        async def _exec_op(op, ctx: dict):
            """Одна операция: возврат (результат, фактическая длительность)."""
            t0 = workflow.now()
            retry = (NO_RETRY if (fixed_mode or
                                  op.activity not in TRANSIENT)
                     else RETRY_3)
            res = await workflow.execute_activity(
                ACTIVITY_MAP[op.activity],
                {"op": op.params, "ctx": ctx},
                start_to_close_timeout=timedelta(
                    seconds=TIMEOUTS.get(op.activity, 600)),
                retry_policy=retry)
            return res or {}, (workflow.now() - t0).total_seconds()

        # 3. Исполнение: adaptive — волновой fan-out DAG (готовые операции
        #    одновременно); fixed — строго по одной (базовый сценарий).
        try:
            done: set = {"env.check"}
            remaining = [k for k in plan.order if k != "env.check"]
            wave = 0
            while remaining:
                ready = [k for k in remaining
                         if all(d in done for d in plan.ops[k].depends_on)]
                if not ready:
                    raise ApplicationError(
                        "Планировщик: операции заблокированы (цикл в DAG?)",
                        non_retryable=True)
                if fixed_mode:
                    ready = ready[:1]        # жёсткая последовательность
                wave += 1
                workflow.logger.info("Шаг %d (%d одновременно): %s",
                                     wave, len(ready), ", ".join(ready))
                tasks = {}
                for key in ready:
                    op = plan.ops[key]
                    ctx: dict = {}
                    for dep in op.depends_on:
                        ctx.update(results.get(dep) or {})
                    tasks[key] = asyncio.create_task(_exec_op(op, ctx))
                outs = await asyncio.gather(*tasks.values(),
                                            return_exceptions=True)
                failed = None
                for key, out in zip(tasks, outs):
                    op = plan.ops[key]
                    if isinstance(out, BaseException):
                        records.append(_record(op, 0.0, False, None))
                        if not isinstance(out, (ActivityError, ApplicationError)):
                            out = ApplicationError(
                                f"{op.activity}: {out}", non_retryable=True)
                        workflow.logger.error("Сбой шага %d на %s: %s",
                                              wave, key, out)
                        if failed is None:
                            failed = out
                    else:
                        res, dt = out
                        # Транзитивный контекст: результат операции = её
                        # собственный вывод + результаты всех зависимостей,
                        # поэтому ip/vmid/ip_id доходят до любых дальних
                        # этапов (ping/проверки сети/active).
                        dep_ctx: dict = {}
                        for dep in op.depends_on:
                            dep_ctx.update(results.get(dep) or {})
                        results[key] = {**dep_ctx, **(res or {})}
                        executed.append(op)
                        records.append(_record(op, dt, True,
                                               res.get("precond_ok")))
                if failed is not None:
                    raise failed
                done.update(ready)
                remaining = [k for k in remaining if k not in done]

        # 4. Saga-откат: компенсации в обратном порядке
        except (ActivityError, ApplicationError) as exc:
            status, error = "failed", str(exc)
            workflow.logger.error("Сбой операции (%s): запускаю компенсации",
                                  error)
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
                        start_to_close_timeout=timedelta(
                            seconds=COMP_TIMEOUT))
                    workflow.logger.info("Компенсация %s выполнена",
                                         op.compensation)
                except ActivityError as cexc:
                    workflow.logger.warning("Компенсация %s не удалась: %s",
                                            op.compensation, str(cexc))

        # 5. Отчёты о развёртывании (принцип 6): артефакт по каждой ВМ
        if status == "ok":
            for vm in spec.get("vms", []):
                name = vm["vm_name"]
                stages = [r for r in records
                          if r["op_key"] == name or
                          r["op_key"].startswith(name + ".")]
                ctx = {k: v for k, v in results.items()}
                try:
                    await workflow.execute_activity(
                        activities.write_report,
                        {"op": dict(vm), "ctx": ctx.get(f"{name}.activate")
                         or {}, "stages": stages},
                        start_to_close_timeout=timedelta(
                            seconds=TIMEOUTS["write_report"]))
                except ActivityError as exc:
                    workflow.logger.warning("Отчёт %s не записан: %s",
                                           name, exc)

        # 6. Журнал наблюдений (фактические длительности -> адаптивность)
        finished = workflow.now()
        duration = (finished - started).total_seconds()
        try:
            await workflow.execute_activity(
                activities.record_metrics,
                {"records": records, "status": status, "spec": spec,
                 "duration_s": round(duration, 1), "plan": plan.summary()},
                start_to_close_timeout=timedelta(
                    seconds=TIMEOUTS["record_metrics"]))
        except ActivityError:
            pass

        return {
            "status": status,
            "error": error,
            "mode": "fixed" if fixed_mode else "adaptive",
            "duration_s": round(duration, 1),
            "plan": plan.summary(),
            "ops": records,
        }
