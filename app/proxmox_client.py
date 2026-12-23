"""Клиент Proxmox VE REST API (pvesh-совместимый).

Аутентификация: `Authorization: PVEAPIToken=<id>=<uuid>` (токен создаётся
на хосте командой `pveum user token add root@pam controller --privsep 0`).
Сертификат PVE самоподписанный, поэтому verify=False (лабораторный стенд).

Отдельные операции (args у ВМ — прямая загрузка с ядра d-i) Proxmox разрешает
только подлинному root@pam: даже токен с privsep 0 получает
"only root can set 'args' config". Поэтому такие операции выполняются
по билету root@pam (PROXMOX_ROOT_PASSWORD в .env).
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
                 verify: bool = False, timeout: int = 30,
                 root_password: str = ""):
        if not token_value or "PASTE" in token_value:
            raise ProxmoxError("PROXMOX_TOKEN_VALUE не задан (см. .env)")
        self.base = f"https://{host}:{port}/api2/json"
        self.node = node
        self.storage = storage
        self.bridge = bridge
        self.verify = verify
        self.timeout = timeout
        self.root_password = root_password
        self._root_headers = None
        self.headers = {
            "Authorization": f"PVEAPIToken={token_id}={token_value}",
        }

    # ---------- низкий уровень ----------

    def _login_root(self) -> dict:
        """Билет root@pam для операций, запрещённых токенам (args)."""
        if not self.root_password:
            raise ProxmoxError(
                "PROXMOX_ROOT_PASSWORD не задан в .env — без него нельзя "
                "создать ВМ с загрузкой с ядра установщика (args)")
        try:
            r = requests.post(f"{self.base}/access/ticket",
                              data={"username": "root@pam",
                                    "password": self.root_password},
                              verify=self.verify, timeout=self.timeout)
        except requests.RequestException as exc:
            raise ProxmoxError(f"Не удалось получить билет root@pam: {exc}") from None
        if r.status_code != 200:
            raise ProxmoxError(
                f"Вход root@pam не удался (HTTP {r.status_code}) — проверьте "
                "PROXMOX_ROOT_PASSWORD в .env")
        data = (r.json() or {}).get("data") or {}
        return {
            "Cookie": f"PVEAuthCookie={data.get('ticket')}",
            "CSRFPreventionToken": str(data.get("CSRFPreventionToken")),
        }

    def _request(self, method: str, path: str, data=None, timeout: int | None = None,
                 as_root: bool = False):
        url = self.base + path
        params = None
        if method == "DELETE" and data:
            # PVE не принимает тело у DELETE: параметры — только в query string
            params = data
            data = None
        attempts = 2 if as_root else 1
        for attempt in range(1, attempts + 1):
            headers = self.headers
            if as_root:
                if not self._root_headers:
                    self._root_headers = self._login_root()
                headers = self._root_headers
            try:
                r = requests.request(method, url, params=params, data=data,
                                     headers=headers, verify=self.verify,
                                     timeout=timeout or self.timeout)
            except requests.RequestException as exc:
                raise ProxmoxError(f"Proxmox недоступен ({url}): {exc}") from None
            if r.status_code == 401 and as_root and attempt < attempts:
                self._root_headers = None  # билет истёк — перелогин и повтор
                continue
            break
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

    @staticmethod
    def build_vm_config(vmid: int, name: str, cores: int, memory_mb: int,
                        disks: list, nic_model: str, bridge: str,
                        storage: str, args: str) -> dict:
        """Чистая функция сборки конфигурации ВМ (удобна для тестов).

        disks: [{size_gb, bus}] bus in scsi|sata|virtio; первый — загрузочный.
        Разные шины/модели NIC = моделирование неоднородного оборудования.
        """
        cfg = {
            "vmid": vmid,
            "name": name,
            "ostype": "l26",
            "cores": cores,
            "memory": memory_mb,
            "balloon": 0,
            "net0": f"{nic_model},bridge={bridge}",
            "vga": "std",
            "agent": 0,
            # Прямая загрузка debian-installer (netboot) + preseed по HTTP.
            # После установки контроллер снимает args (см. clear_boot_args).
            # args — root-only в PVE, поэтому as_root=True (билет root@pam).
            "args": args,
        }
        # каждому диску — ключ своей шины с независимым индексом
        counters = {"scsi": 0, "sata": 0, "virtio": 0}
        for d in disks:
            bus = d["bus"]
            cfg[f"{bus}{counters[bus]}"] = f"{storage}:{d['size_gb']}"
            counters[bus] += 1
        if "scsi0" in cfg:
            cfg["scsihw"] = "virtio-scsi-single"
        # порядок загрузки — по ключу загрузочного (первого) диска
        cfg["boot"] = f"order={disks[0]['bus']}0"
        return cfg

    def create_vm(self, vmid: int, name: str, cores: int, memory_mb: int,
                  disks: list, nic_model: str, args: str) -> None:
        cfg = self.build_vm_config(vmid, name, cores, memory_mb, disks,
                                   nic_model, self.bridge, self.storage, args)
        self._request("POST", f"/nodes/{self.node}/qemu", data=cfg,
                      timeout=60, as_root=True)

    def start_vm(self, vmid: int) -> None:
        self._request("POST", f"/nodes/{self.node}/qemu/{vmid}/status/start",
                      timeout=120)

    def stop_vm(self, vmid: int) -> None:
        self._request("POST", f"/nodes/{self.node}/qemu/{vmid}/status/stop",
                      timeout=120)

    def vm_config(self, vmid: int) -> dict:
        """Текущая конфигурация ВМ (GET .../config)."""
        return self._request("GET",
                             f"/nodes/{self.node}/qemu/{vmid}/config") or {}

    def clear_boot_args(self, vmid: int) -> None:
        """Убирает -kernel/-initrd: следующая загрузка — с диска (scsi0).

        ВАЖНО: обновление конфигурации ВМ в PVE — это PUT .../qemu/{vmid}/config
        (без /config API отвечает 501 "not implemented").
        delete=args — root-only в PVE, поэтому билет root@pam."""
        self._request("PUT", f"/nodes/{self.node}/qemu/{vmid}/config",
                      data={"delete": "args"}, as_root=True)

    def set_boot_order(self, vmid: int, disk: str = "scsi0") -> None:
        """Явно задаёт порядок загрузки: только системный диск."""
        self._request("PUT", f"/nodes/{self.node}/qemu/{vmid}/config",
                      data={"boot": f"order={disk}"})

    def delete_vm_config_keys(self, vmid: int, keys: list) -> None:
        """Удаляет ключи конфигурации (например, носитель установщика ide2)."""
        if keys:
            self._request("PUT", f"/nodes/{self.node}/qemu/{vmid}/config",
                          data={"delete": ",".join(keys)})

    def delete_vm(self, vmid: int) -> None:
        try:
            if self.vm_status(vmid) == "running":
                self.stop_vm(vmid)
                self.wait_status(vmid, "stopped", 120)
        except ProxmoxError:
            pass  # ВМ могла уже не существовать
        # PVE API: у DELETE /qemu/{vmid} допустимы только purge и skiplock
        # (параметра destroy в схеме нет — сам метод уничтожает ВМ)
        self._request("DELETE", f"/nodes/{self.node}/qemu/{vmid}",
                      data={"purge": 1},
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
