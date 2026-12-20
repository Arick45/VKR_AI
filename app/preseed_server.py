"""HTTP-сервер контроллера (порт 8003, изнутри контейнера).

Маршруты:
  GET /preseed/{vmid}.cfg  — preseed-конфиг для debian-installer
                             (шаблон preseed/debian13.cfg.tpl + спецификация
                             из /data/specs/{vmid}.json, пишет activity create_vm);
  GET /boot2disk/{vmid}    — сигнал «установка завершена» (вызывается из
                             late_command установщика);
  GET /healthz             — проверка живости.
"""
from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from app.config import Config


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


def render_preseed(vmid: str) -> str | None:
    spec_path = os.path.join(Config.DATA_DIR, "specs", f"{vmid}.json")
    if not os.path.exists(spec_path):
        return None
    spec = json.loads(_read(spec_path))
    tpl_path = os.environ.get("PRESEED_TEMPLATE",
                              "/app/preseed/debian13.cfg.tpl")
    tpl = _read(tpl_path)
    pub = ""
    pub_path = os.path.join(Config.DATA_DIR, "ssh", "id_ed25519.pub")
    if os.path.exists(pub_path):
        pub = _read(pub_path).strip()
    m = urlparse(Config.DEBIAN_MIRROR)
    repl = {
        "__HOSTNAME__": spec["name"],
        "__IP__": spec["ip"],
        "__NETMASK__": spec.get("netmask", Config.NETMASK),
        "__GATEWAY__": spec.get("gateway", Config.GATEWAY),
        "__DNS__": spec.get("dns", Config.DNS),
        "__MIRROR_HOST__": m.hostname or "deb.debian.org",
        "__MIRROR_DIR__": m.path or "/debian",
        "__USER__": Config.VM_USER,
        "__PASSHASH__": Config.VM_PASSWORD_HASH,
        "__PUBKEY__": pub,
        "__CTRLURL__": f"http://{Config.CTRL_IP}:{Config.CTRL_HTTP_PORT}",
        "__VMID__": vmid,
    }
    for k, v in repl.items():
        tpl = tpl.replace(k, str(v))
    return tpl


class Handler(BaseHTTPRequestHandler):
    server_version = "DeployController/1.0"

    def _send(self, code: int, body: str,
              ctype: str = "text/plain; charset=utf-8") -> None:
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802 (http.server API)
        path = urlparse(self.path).path.rstrip("/")
        if path == "/healthz":
            return self._send(200, "ok")
        if path.startswith("/preseed/"):
            vmid = path.split("/")[-1].removesuffix(".cfg")
            if not vmid.isdigit():
                return self._send(404, "vmid должен быть числом\n")
            cfg = render_preseed(vmid)
            if cfg is None:
                return self._send(
                    404, f"нет спецификации для vmid {vmid}\n")
            return self._send(200, cfg)
        if path.startswith("/boot2disk/"):
            vmid = path.split("/")[-1]
            if not vmid.isdigit():
                return self._send(404, "vmid должен быть числом\n")
            signals = os.path.join(Config.DATA_DIR, "signals")
            os.makedirs(signals, exist_ok=True)
            with open(os.path.join(signals, f"boot2disk-{vmid}"), "w") as f:
                f.write("1")
            return self._send(200, "ok")
        return self._send(404, "not found; см. /preseed/{vmid}.cfg, "
                               "/boot2disk/{vmid}, /healthz\n")

    def log_message(self, fmt: str, *args) -> None:
        print("[preseed]", fmt % args, flush=True)


def serve_preseed() -> None:
    srv = ThreadingHTTPServer(("0.0.0.0", Config.CTRL_HTTP_PORT), Handler)
    srv.serve_forever()
