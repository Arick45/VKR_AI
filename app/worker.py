"""Точка входа контроллера: preseed-сервер (HTTP) + Temporal worker."""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import threading

from concurrent.futures import ThreadPoolExecutor

from temporalio.client import Client
from temporalio.worker import Worker

from app import activities, workflows
from app.config import Config
from app.preseed_server import serve_preseed

LOG = logging.getLogger("controller")


def ensure_dirs() -> None:
    for d in (Config.DATA_DIR,
              os.path.join(Config.DATA_DIR, "ssh"),
              os.path.join(Config.DATA_DIR, "signals"),
              os.path.join(Config.DATA_DIR, "specs")):
        os.makedirs(d, exist_ok=True)


def ensure_ssh_key() -> str:
    """SSH-ключ контроллера: закрытый — в /data/ssh, открытый внедряется
    в целевые ВМ через preseed (late_command)."""
    key = os.path.join(Config.DATA_DIR, "ssh", "id_ed25519")
    if not os.path.exists(key):
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "",
             "-C", "deploy-controller", "-f", key],
            check=True)
        LOG.info("Сгенерирован SSH-ключ контроллера: %s", key)
    return key


async def run_worker() -> None:
    client = None
    delay = 2
    for attempt in range(1, 61):
        try:
            client = await Client.connect(Config.TEMPORAL_ADDRESS)
            break
        except Exception as exc:
            LOG.warning("Temporal ещё не готов (%s); попытка %d/60, пауза %d c",
                        exc, attempt, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 15)
    if client is None:
        raise RuntimeError("Temporal недоступен после 60 попыток "
                           f"({Config.TEMPORAL_ADDRESS})")
    worker = Worker(
        client,
        task_queue=Config.TASK_QUEUE,
        # синхронные активности: обязателен пул потоков (temporalio >= 1.7)
        activity_executor=ThreadPoolExecutor(max_workers=10),
        workflows=[workflows.DeployInfrastructure],
        activities=activities.ALL,
    )
    LOG.info("Worker запущен (task_queue=%s), preseed на порту %s",
             Config.TASK_QUEUE, Config.CTRL_HTTP_PORT)
    await worker.run()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ensure_dirs()
    ensure_ssh_key()
    threading.Thread(target=serve_preseed, daemon=True,
                     name="preseed-http").start()
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
