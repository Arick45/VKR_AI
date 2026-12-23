"""Журнал фактических наблюдений: /data/metrics.json.

Из журнала планировщик получает адаптивные оценки:
  tau_i  — EMA фактической длительности успешных выполнений;
  p_i    — частота сбоев (со сглаживанием Лапласа);
  coverage — покрытие предусловий (для P_miss, тройка Хора).
"""
from __future__ import annotations

import json
import os

from app.config import Config

EMA_ALPHA = 0.3


def _path() -> str:
    return os.path.join(Config.DATA_DIR, "metrics.json")


def load() -> list:
    try:
        with open(_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def append_records(records: list) -> int:
    data = load()
    data.extend(records)
    os.makedirs(Config.DATA_DIR, exist_ok=True)
    with open(_path(), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    return len(data)


def op_stats() -> dict:
    """Агрегирует журнал по типам операций."""
    acc: dict = {}
    for rec in load():
        t = rec.get("op_type")
        if not t:
            continue
        s = acc.setdefault(t, {"n": 0, "ok": 0, "fail": 0, "tau": 0.0,
                               "precond_n": 0, "precond_ok": 0})
        s["n"] += 1
        if rec.get("ok"):
            s["ok"] += 1
            actual = float(rec.get("actual_s") or 0)
            s["tau"] = actual if s["ok"] == 1 else \
                (1 - EMA_ALPHA) * s["tau"] + EMA_ALPHA * actual
        else:
            s["fail"] += 1
        if rec.get("precond_ok") is not None:
            s["precond_n"] += 1
            if rec["precond_ok"]:
                s["precond_ok"] += 1
    out = {}
    for t, s in acc.items():
        # сглаживание Лапласа: +1 успех / +2 наблюдения
        p = (s["fail"] + 1) / (s["n"] + 2)
        coverage = None
        if s["precond_n"] > 0:
            coverage = (s["precond_ok"] + 1) / (s["precond_n"] + 2)
        out[t] = {"p": round(p, 4), "tau": round(s["tau"], 1),
                  "coverage": round(coverage, 3) if coverage is not None else None}
    return {"ops": out}
