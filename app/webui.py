"""Веб-приложение управления заданиями (слайды 05/08): FastAPI + SPA.

REST API (порт 8004, изнутри контейнера):
  GET  /api/deployments            — журнал заданий + live-прогресс
  POST /api/deployments            — запуск развёртывания {"mode", "vms": [...]}
  GET  /api/deployments/{id}       — детали: этапы, веса, прогресс
  POST /api/deployments/{id}/cancel — отмена (saga-компенсации в workflow)
  GET  /api/stages                 — шкала этапов: веса ω (слайд 10/11)
  GET  /api/netbox/devices         — устройства NetBox (синхронизация профиля)
  GET  /api/healthz                — живость

Прогресс задания считается по «шкале прогресса» (слайд 10, формулы 1-2
презентации): P = Σ ω_i·p_i, где ω_i = E[T_i]/ΣE[T] — вес этапа,
p_i ∈ [0,1] — готовность этапа (0 или 1 после завершения).
"""
from __future__ import annotations

import asyncio
import os
import time

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field
from temporalio.api.enums.v1 import EventType as Et

from app import planner, spec as spec_mod, storage
from app.config import Config
from app.netbox_client import NetBoxClient, NetBoxError
from app.spec import SpecError

app = FastAPI(title="VKR deploy controller", version="2.0")

_CLIENT = None


async def _temporal():
    global _CLIENT
    if _CLIENT is None:
        from temporalio.client import Client
        # короткий таймаут коннекта: UI не должен висеть 100 c, если
        # worker/Temporal временно недоступен
        _CLIENT = await asyncio.wait_for(
            Client.connect(Config.TEMPORAL_ADDRESS), timeout=6)
    return _CLIENT


class DiskIn(BaseModel):
    size_gb: int = Field(ge=4, le=200)
    bus: str = "scsi"


class VmIn(BaseModel):
    vm_name: str
    role: str = "web"
    cores: int = Field(default=2, ge=1, le=8)
    memory: int = Field(default=2048, ge=512, le=8192)
    disks: list[DiskIn] = Field(default_factory=lambda: [DiskIn()])
    nic_model: str = "virtio"
    net_mode: str = "static"


class DeployIn(BaseModel):
    mode: str = "adaptive"
    vms: list[VmIn]


def _spec_payload(body: DeployIn) -> dict:
    raw = {"mode": body.mode,
           "vms": [v.model_dump() for v in body.vms]}
    try:
        return spec_mod.normalize_spec(raw)
    except SpecError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


async def _poll_and_store():
    """Дос poll фонового обновления: статусы running-заданий из Temporal."""
    while True:
        try:
            client = await _temporal()
            for row in storage.running():
                try:
                    h = client.get_workflow_handle(row["wf_id"])
                    desc = await h.describe()
                    status = str(desc.status).rsplit(".", 1)[-1].lower()
                    if status != "running":
                        try:
                            result = await h.result()
                        except Exception as exc:
                            storage.finish(row["id"], "failed",
                                           error=str(exc)[:2000])
                        else:
                            storage.finish(row["id"],
                                           result.get("status", status),
                                           result=result)
                except Exception:
                    pass  # workflow мог ещё не зарегистрироваться
        except Exception:
            pass
        await asyncio.sleep(3)


@app.on_event("startup")
async def _start_poller():
    asyncio.create_task(_poll_and_store())


async def _progress(row: dict) -> dict:
    """Прогресс по шкале весов: доля Σω выполненных этапов."""
    spec = {"mode": row.get("mode", "adaptive"), "vms": row.get("vms", [])}
    try:
        plan = planner.build_plan(spec, {})
    except SpecError:
        plan = None
    out = {"progress": None, "stages": []}
    if plan is None:
        return out
    total = sum(plan.weights().values())
    done_weight, stages = 0.0, []
    if row.get("status") == "running":
        try:
            client = await _temporal()
            h = client.get_workflow_handle(row["wf_id"])
            history = await h.fetch_history()
            done_keys = set()
            names = {}
            for ev in history.events:
                if ev.event_type == Et.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED:
                    a = ev.activity_task_scheduled_attributes
                    names[ev.event_id] = a.activity_type.name
                elif ev.event_type in (
                        Et.EVENT_TYPE_ACTIVITY_TASK_COMPLETED,
                        Et.EVENT_TYPE_ACTIVITY_TASK_FAILED):
                    a = (ev.activity_task_completed_attributes
                         if ev.event_type ==
                         Et.EVENT_TYPE_ACTIVITY_TASK_COMPLETED
                         else ev.activity_task_failed_attributes)
                    nm = names.get(a.scheduled_event_id, "")
                    # ключ операции = <vm>.<activity> (см. planner)
                    for k in plan.order:
                        if k != "env.check" and k.split(".", 1)[1] == nm:
                            done_keys.add(k)
            for k in plan.order:
                w = plan.weights().get(k, 0.0)
                if k == "env.check" or k in done_keys:
                    done_weight += w
                stages.append({"op": k, "weight": w,
                               "done": k == "env.check" or k in done_keys})
        except Exception:
            pass  # история недоступна (workflow ещё стартует) — 0%
    else:
        done_weight = total
        stages = [{"op": k, "weight": plan.weights().get(k, 0.0), "done": True}
                  for k in plan.order]
    out["progress"] = round(done_weight / total, 3) if total > 0 else 1.0
    out["stages"] = stages
    ps = (getattr(plan, "amdahl", lambda: None)() or {})
    out["amdahl"] = ps
    return out


@app.get("/api/healthz")
async def healthz():
    return {"ok": True}


@app.get("/api/stages")
async def stages():
    """Справочник формы + шкала этапов: веса ω по E[T] (слайды 10-11)."""
    demo = spec_mod.normalize_spec(
        {"mode": "adaptive", "vms": [dict(spec_mod.ROLE_PRESETS["web"],
                                          vm_name="web-00")]})
    plan = planner.build_plan(demo, {})
    return {
        "roles": {r: p for r, p in spec_mod.ROLE_PRESETS.items()},
        "busses": spec_mod.BUSSES,
        "nic_models": spec_mod.NIC_MODELS,
        "net_modes": spec_mod.NET_MODES,
        "modes": ["adaptive", "fixed"],
        "weights_example": plan.weights(),
        "amdahl_example": plan.amdahl(),
        "expected_makespan_s": round(plan.expected_makespan, 1),
    }


@app.get("/api/netbox/devices")
async def netbox_devices():
    """Устройства NetBox для «Синхронизировать из NetBox» (слайды 04/07)."""
    nb = NetBoxClient(Config.NETBOX_URL, Config.NETBOX_TOKEN)
    try:
        devs = nb._get_list("/dcim/devices/", {"limit": 200})
    except NetBoxError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return [{"id": d.get("id"), "name": d.get("name"),
             "role": (d.get("role") or {}).get("slug"),
             "status": (d.get("status") or {}).get("value"),
             "primary_ip": ((d.get("primary_ip4") or {})
                            .get("address", "").split("/")[0]),
             "custom_fields": d.get("custom_fields") or {}} for d in devs]


@app.post("/api/deployments")
async def create_deployment(body: DeployIn):
    spec = _spec_payload(body)
    from app.workflows import DeployInfrastructure
    wf_id = f"deploy-{int(time.time() * 1000)}"
    client = await _temporal()
    handle = await client.start_workflow(
        DeployInfrastructure.run, spec, id=wf_id,
        task_queue=Config.TASK_QUEUE,
        memo={"vms": ", ".join(v["vm_name"] for v in spec["vms"]),
              "mode": spec["mode"]})
    dep_id = storage.create(wf_id, spec)
    return {"id": dep_id, "wf_id": wf_id,
            "temporal_ui": f"http://{Config.CTRL_IP}:8080/namespaces/default"
                           f"/workflows/{wf_id}/history"}


@app.get("/api/deployments")
async def list_deployments():
    rows = storage.list_all()
    out = []
    for r in rows:
        item = {"id": r["id"], "wf_id": r["wf_id"], "mode": r["mode"],
                "vms": r["vms"], "status": r["status"],
                "created_at": r["created_at"], "error": r.get("error")}
        if r["status"] == "running":
            try:
                item.update(await _progress(r))
            except Exception:
                item["progress"] = None
        else:
            res = r.get("result") or {}
            item["duration_s"] = res.get("duration_s")
            item["plan"] = res.get("plan")
        out.append(item)
    return out


@app.get("/api/deployments/{dep_id}")
async def deployment_detail(dep_id: int):
    r = storage.get(dep_id)
    if not r:
        raise HTTPException(status_code=404, detail="задание не найдено")
    out = dict(r)
    try:
        out.update(await _progress(r))
    except Exception:
        pass
    return out


@app.post("/api/deployments/{dep_id}/cancel")
async def cancel_deployment(dep_id: int):
    r = storage.get(dep_id)
    if not r:
        raise HTTPException(status_code=404, detail="задание не найдено")
    if r["status"] != "running":
        raise HTTPException(status_code=409, detail="задание уже завершено")
    client = await _temporal()
    h = client.get_workflow_handle(r["wf_id"])
    await h.cancel()   # workflow получит cancellation -> saga-компенсации
    return {"cancelling": True}


@app.get("/", response_class=HTMLResponse)
async def index():
    path = os.path.join(os.path.dirname(__file__), "static", "index.html")
    with open(path, encoding="utf-8") as f:
        return HTMLResponse(f.read())
