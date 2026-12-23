"""Клиент NetBox REST API.

Автоматически подбирает схему аутентификации: сначала классический
`Authorization: Token <ключ>`, при отказе (401/403) — `Authorization: Bearer`.
"""
from __future__ import annotations

import ipaddress

import requests


class NetBoxError(RuntimeError):
    pass


class NetBoxClient:
    def __init__(self, base_url: str, token: str, timeout: int = 15):
        if not token or "PASTE" in token:
            raise NetBoxError("NETBOX_TOKEN не задан (см. .env)")
        self.base = base_url.rstrip("/")
        self.api = self.base + "/api"
        self.token = token
        self.timeout = timeout
        self._mode: str | None = None  # "token" | "bearer"

    # ---------- низкий уровень ----------

    @property
    def auth_mode(self) -> str | None:
        return self._mode

    def _headers(self, mode: str) -> dict:
        kind = "Bearer" if mode == "bearer" else "Token"
        return {
            "Authorization": f"{kind} {self.token}",
            "Accept": "application/json",
        }

    def _request(self, method: str, path: str, payload=None, params=None):
        url = self.api + path
        modes = [self._mode] if self._mode else ["token", "bearer"]
        last_body = ""
        for mode in modes:
            try:
                r = requests.request(
                    method, url, params=params, json=payload,
                    headers=self._headers(mode), timeout=self.timeout,
                )
            except requests.RequestException as exc:
                raise NetBoxError(f"NetBox недоступен ({url}): {exc}") from None
            if r.status_code in (401, 403) and self._mode is None:
                last_body = r.text[:200]
                continue  # пробуем вторую схему аутентификации
            if r.status_code >= 400:
                raise NetBoxError(
                    f"NetBox {method} {path} -> HTTP {r.status_code}: {r.text[:300]}"
                )
            self._mode = mode
            if not r.content or "json" not in r.headers.get("Content-Type", ""):
                return {}
            return r.json()
        raise NetBoxError(f"NetBox отклонил токен (401/403). Ответ: {last_body}")

    def _get_list(self, path: str, params: dict) -> list:
        data = self._request("GET", path, params=params)
        if isinstance(data, dict):
            return data.get("results", [])
        return data or []

    def _get_one(self, path: str, params: dict):
        res = self._get_list(path, params)
        return res[0] if res else None

    def _ensure(self, path: str, key: str, value, payload: dict) -> int:
        obj = self._get_one(path, {key: value})
        if obj:
            return obj["id"]
        return self._request("POST", path, payload)["id"]

    # ---------- служебное ----------

    def status(self) -> dict:
        return self._request("GET", "/status/") or {}

    # ---------- IPAM ----------

    def ensure_prefix(self, prefix: str) -> int:
        return self._ensure("/ipam/prefixes/", "prefix", prefix,
                            {"prefix": prefix, "status": "active"})

    def available_ip(self, prefix_id: int, first_ip: str, last_ip: str) -> str | None:
        data = self._request("GET", f"/ipam/prefixes/{prefix_id}/available-ips/",
                             params={"limit": 256})
        lo = ipaddress.ip_address(first_ip)
        hi = ipaddress.ip_address(last_ip)
        for item in data or []:
            addr = ipaddress.ip_address(str(item["address"]).split("/")[0])
            if lo <= addr <= hi:
                return str(addr)
        return None

    def create_ip(self, address: str, description: str = "", status: str = "active") -> int:
        obj = self._get_one("/ipam/ip-addresses/", {"address": address})
        if obj:
            return obj["id"]
        payload = {"address": address, "status": status, "description": description}
        return self._request("POST", "/ipam/ip-addresses/", payload)["id"]

    def create_ip_strict(self, address: str, description: str = "",
                         status: str = "active") -> int:
        """Создаёт IP без предварительной проверки существования.

        При параллельной развёртке «проверил-потом-создал» гонится: две
        активности берут один свободный адрес. Здесь NetBox сам отвечает
        HTTP 400, если адрес уже занят — вызывающий берёт следующий."""
        payload = {"address": address, "status": status,
                   "description": description}
        return self._request("POST", "/ipam/ip-addresses/", payload)["id"]

    def mark_ip(self, address: str, description: str) -> int:
        return self.create_ip(address, description, status="reserved")

    def delete_ip(self, ip_id: int) -> None:
        self._request("DELETE", f"/ipam/ip-addresses/{ip_id}/")

    def delete_deployment_ips(self, name: str, prefix: str) -> list[str]:
        """Удаляет все IP, выделенные контроллером для одной ВМ.

        Статические IP до завершения развёртывания не имеют primary_ip4,
        поэтому ориентируемся на метку, записанную allocate_ip/resolve_ip.
        """
        descriptions = {f"выделена ВМ {name}", f"DHCP-адрес ВМ {name}"}
        rows = self._get_list("/ipam/ip-addresses/",
                              {"parent": prefix, "limit": 1000})
        released = []
        for row in rows:
            if row.get("description") in descriptions:
                self.delete_ip(row["id"])
                released.append(row.get("address", str(row["id"])))
        return released

    def assign_ip(self, ip_id: int, interface_id: int) -> None:
        self._request("PATCH", f"/ipam/ip-addresses/{ip_id}/", {
            "assigned_object_type": "dcim.interface",
            "assigned_object_id": interface_id,
        })

    # ---------- DCIM ----------

    def ensure_site(self, name: str, slug: str) -> int:
        return self._ensure("/dcim/sites/", "slug", slug,
                            {"name": name, "slug": slug, "status": "active"})

    def ensure_manufacturer(self, name: str, slug: str) -> int:
        return self._ensure("/dcim/manufacturers/", "slug", slug,
                            {"name": name, "slug": slug})

    def ensure_device_type(self, model: str, manufacturer_id: int) -> int:
        return self._ensure("/dcim/device-types/", "slug", model,
                            {"model": model, "slug": model,
                             "manufacturer": manufacturer_id})

    def ensure_platform(self, name: str, slug: str) -> int:
        return self._ensure("/dcim/platforms/", "slug", slug,
                            {"name": name, "slug": slug})

    def ensure_device_role(self, name: str, slug: str) -> int:
        return self._ensure("/dcim/device-roles/", "slug", slug,
                            {"name": name, "slug": slug, "color": "9e9e9e"})

    def get_device(self, name: str):
        return self._get_one("/dcim/devices/", {"name": name})

    def create_device(self, name: str, role_id: int, site_id: int,
                      type_id: int, platform_id: int) -> int:
        obj = self._get_one("/dcim/devices/", {"name": name})
        if obj:
            return obj["id"]
        payload = {
            "name": name, "role": role_id, "site": site_id,
            "device_type": type_id, "platform": platform_id, "status": "planned",
        }
        return self._request("POST", "/dcim/devices/", payload)["id"]

    def patch_device(self, device_id: int, payload: dict) -> None:
        self._request("PATCH", f"/dcim/devices/{device_id}/", payload)

    def delete_device(self, device_id: int) -> None:
        self._request("DELETE", f"/dcim/devices/{device_id}/")

    def create_interface(self, device_id: int, name: str = "eth0") -> int:
        obj = self._get_one("/dcim/interfaces/",
                            {"device_id": device_id, "name": name})
        if obj:
            return obj["id"]
        payload = {"device": device_id, "name": name, "type": "1000base-t"}
        return self._request("POST", "/dcim/interfaces/", payload)["id"]
