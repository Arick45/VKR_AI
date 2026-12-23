"""Журнал заданий развёртывания (слайды 05/08: веб-приложение, управление).

Слой хранилища изолирован: сейчас SQLite (/data/deployments.db), замена
на PostgreSQL — только этот модуль (см. главу 2, границы реализации).
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

from app.config import Config

_LOCK = threading.Lock()


def _db_path() -> str:
    return os.path.join(Config.DATA_DIR, "deployments.db")


def _conn() -> sqlite3.Connection:
    os.makedirs(Config.DATA_DIR, exist_ok=True)
    c = sqlite3.connect(_db_path(), timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("""CREATE TABLE IF NOT EXISTS deployments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        wf_id TEXT NOT NULL,
        mode TEXT NOT NULL DEFAULT 'adaptive',
        vms TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'running',
        error TEXT,
        created_at REAL NOT NULL,
        finished_at REAL,
        result TEXT
    )""")
    return c


def create(wf_id: str, spec: dict) -> int:
    with _LOCK, _conn() as c:
        cur = c.execute(
            "INSERT INTO deployments (wf_id, mode, vms, status, created_at)"
            " VALUES (?, ?, ?, 'running', ?)",
            (wf_id, spec.get("mode", "adaptive"),
             json.dumps(spec.get("vms", []), ensure_ascii=False),
             time.time()))
        return int(cur.lastrowid)


def finish(deployment_id: int, status: str, result: dict = None,
           error: str = None) -> None:
    with _LOCK, _conn() as c:
        c.execute(
            "UPDATE deployments SET status=?, finished_at=?, error=?, "
            "result=? WHERE id=?",
            (status, time.time(), error,
             json.dumps(result, ensure_ascii=False) if result else None,
             deployment_id))


def _row(r: sqlite3.Row) -> dict:
    d = dict(r)
    try:
        d["vms"] = json.loads(d.get("vms") or "[]")
    except ValueError:
        d["vms"] = []
    try:
        d["result"] = json.loads(d["result"]) if d.get("result") else None
    except ValueError:
        d["result"] = None
    return d


def get(deployment_id: int) -> dict | None:
    with _conn() as c:
        r = c.execute("SELECT * FROM deployments WHERE id=?",
                      (deployment_id,)).fetchone()
        return _row(r) if r else None


def get_by_wf(wf_id: str) -> dict | None:
    with _conn() as c:
        r = c.execute("SELECT * FROM deployments WHERE wf_id=?",
                      (wf_id,)).fetchone()
        return _row(r) if r else None


def list_all(limit: int = 50) -> list:
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM deployments ORDER BY id DESC LIMIT ?",
            (limit,)).fetchall()
        return [_row(r) for r in rows]


def running() -> list:
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM deployments WHERE status='running' "
            "ORDER BY id DESC").fetchall()
        return [_row(r) for r in rows]
