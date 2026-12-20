"""Клиент Proxmox VE REST API (pvesh-совместимый).

Аутентификация: `Authorization: PVEAPIToken=<id>=<uuid>` (токен создаётся
на хосте командой `pveum user token add root@pam controller --privsep 0`).
Сертификат PVE самоподписанный, поэтому verify=False (лабораторный стенд).
"""
from __future__ import annotations

import time

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


class ProxmoxError(RuntimeError):
    pass


class ProxmoxClient:
    def __init__(self, host: str, port: int, token_id: str, token_value: str,
                 node: str = "pve", storage: str = "local-lvm", bridge: str = "vmbr0",
                 verify: bool = False, timeout: int = 30):
        if not token_value or "PASTE" in token_value:
            raise ProxmoxError("PROXMOX_TOKEN_VALUE не задан (см. .env)")
        self.base = f"https://{host}:{port}/api2/json"
        self.node = node
        self.storage = storage
        self.bridge = bridge
        self.verify = verify
        self.timeout = timeout
        self.headers = {
            "Authorization": f"PVEAPIToken={token_id}={token_value}",
        }

    # ---------- низкий уровень ----------

    def _request(self, method: str, path: str, data=None, timeout: int | None = None):
        url = self.base + path
        try:
            r = requests.request(method, url, data=data, headers=self.headers,
                                 verify=self.verify, timeout=timeout or self.timeout)
        except requests.RequestException as exc:
            raise ProxmoxError(f"Proxmox недоступен ({url}): {exc}") from None
        if r.status_code >= 400:
            raise ProxmoxError(
                f"PVE {method} {path} -> HTTP {r.status_code}: {r.text[:300]}"
            )
        try:
            return r.json().get("data")
        except ValueError:
            return None

    # ---------- чтение ----------

    def version(self) -> dict:
        return self._request("GET", "/version") or {}

    def node_status(self) -> dict:
        return self._request("GET", f"/nodes/{self.node}/status") or {}

    def storages(self) -> list:
        return self._request("GET", f"/nodes/{self.node}/storage") or []

    def networks(self) -> list:
        return self._request("GET", f"/nodes/{self.node}/network") or []

    def next_vmid(self) -> int:
        return int(self._request("GET", "/cluster/nextid"))

    def list_vms(self) -> list:
        return self._request("GET", f"/nodes/{self.node}/qemu") or []

    def vm_status(self, vmid: int) -> str | None:
        data = self._request("GET", f"/nodes/{self.node}/qemu/{vmid}/status/current")
        return (data or {}).get("status")

    # ---------- ВМ ----------

    def create_vm(self, vmid: int, name: str, cores: int, memory_mb: int,
                  disk_gb: int, args: str) -> None:
        data = {
            "vmid": vmid,
            "name": name,
            "ostype": "l26",
            "cores": cores,
            "memory": memory_mb,
            "balloon": 0,
            "scsi0": f"{self.storage}:{disk_gb}",
            "net0": f"virtio,bridge={self.bridge}",
            "vga": "std",
            "agent": 0,
            "boot": "order=scsi0",
            # Прямая загрузка debian-installer (netboot) + preseed по HTTP.
            # После установки контроллер снимает args (см. clear_boot_args).
            "args": args,
        }
        self._request("POST", f"/nodes/{self.node}/qemu", data=data, timeout=60)

    def start_vm(self, vmid: int) -> None:
        self._request("POST", f"/nodes/{self.node}/qemu/{vmid}/status/start",
                      timeout=120)

    def stop_vm(self, vmid: int) -> None:
        self._request("POST", f"/nodes/{self.node}/qemu/{vmid}/status/stop",
                      timeout=120)

    def clear_boot_args(self, vmid: int) -> None:
        """Убирает -kernel/-initrd: следующая загрузка — с диска (scsi0)."""
        self._request("PUT", f"/nodes/{self.node}/qemu/{vmid}",
                      data={"delete": "args"})

    def delete_vm(self, vmid: int) -> None:
        try:
            if self.vm_status(vmid) == "running":
                self.stop_vm(vmid)
                self.wait_status(vmid, "stopped", 120)
        except ProxmoxError:
            pass  # ВМ могла уже не существовать
        self._request("DELETE", f"/nodes/{self.node}/qemu/{vmid}",
                      data={"purge": 1, "destroy_unreferenced_disks": 1},
                      timeout=120)

    def wait_status(self, vmid: int, want: str, timeout: int, poll: int = 5) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                st = self.vm_status(vmid)
            except ProxmoxError:
                st = None
            if st == want:
                return True
            time.sleep(poll)
        raise ProxmoxError(
            f"ВМ {vmid}: статус {want!r} не достигнут за {timeout} с")
