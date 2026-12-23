"""Спецификации ВМ: профили оборудования и режимы сети (слайд 07, гл. 1.3).

Профиль ВМ задаётся CLI/API/NetBox custom fields и валидируется до старта
критичных операций (слайд 09 — предварительная проверка выполнимости):
  cores   1..8          vCPU
  memory  512..8192     МБ
  disks   1..4 диска    [{size_gb, bus}]  bus in {scsi, sata, virtio}
  nic_model             virtio | e1000    (модель сетевого адаптера)
  net_mode              static | dhcp     (адрес: из пула NetBox / от DHCP)
  role                  имя роли -> плейбук /app/playbooks/<role>.yml
"""
from __future__ import annotations

import re

BUSSES = ("scsi", "sata", "virtio")
NIC_MODELS = ("virtio", "e1000")
NET_MODES = ("static", "dhcp")

ROLE_PRESETS = {
    "web":           {"cores": 2, "memory": 2048, "disks": [{"size_gb": 16, "bus": "scsi"}], "nic_model": "virtio", "net_mode": "static"},
    "db":            {"cores": 2, "memory": 2048, "disks": [{"size_gb": 16, "bus": "scsi"}], "nic_model": "virtio", "net_mode": "static"},
    "docker_host":   {"cores": 2, "memory": 4096, "disks": [{"size_gb": 20, "bus": "virtio"}], "nic_model": "virtio", "net_mode": "static"},
    "postgres_host": {"cores": 2, "memory": 4096, "disks": [{"size_gb": 20, "bus": "virtio"}, {"size_gb": 20, "bus": "scsi"}], "nic_model": "virtio", "net_mode": "static"},
}

_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}$")

# NetBox custom fields -> профиль (слайды 04/07: синхронизация из NetBox)
CF_FIELDS = ("vm_cores", "vm_memory", "vm_disk_gb", "disk_bus", "nic_model", "net_mode")


class SpecError(ValueError):
    """Некорректная спецификация: выявляется ДО начала установки (слайд 09)."""


def normalize_vm(vm: dict) -> dict:
    """Приводит спецификацию ВМ к каноническому виду; бросает SpecError."""
    name = str(vm.get("vm_name") or "").strip().lower()
    if not _NAME_RE.match(name):
        raise SpecError(f"имя ВМ {name!r}: нужно [a-z][a-z0-9-], 2..31 символов")
    role = str(vm.get("role") or "web").strip().lower().replace("-", "_")
    preset = dict(ROLE_PRESETS.get(role) or ROLE_PRESETS["web"])

    out = {"vm_name": name, "role": role}

    cores = vm.get("cores", preset["cores"])
    if not isinstance(cores, int) or not 1 <= cores <= 8:
        raise SpecError(f"{name}: cores должно быть 1..8")
    out["cores"] = cores

    memory = vm.get("memory", preset["memory"])
    if not isinstance(memory, int) or not 512 <= memory <= 8192:
        raise SpecError(f"{name}: memory должно быть 512..8192 МБ")
    out["memory"] = memory

    raw_disks = vm.get("disks")
    if raw_disks is None:
        raw_disks = preset["disks"]
    if not isinstance(raw_disks, list) or not 1 <= len(raw_disks) <= 4:
        raise SpecError(f"{name}: дисков должно быть 1..4")
    disks = []
    for d in raw_disks:
        size = int(d.get("size_gb", 0))
        bus = str(d.get("bus", "scsi")).lower()
        if not 4 <= size <= 200:
            raise SpecError(f"{name}: размер диска {size} ГиБ вне 4..200")
        if bus not in BUSSES:
            raise SpecError(f"{name}: шина {bus!r} не из {BUSSES}")
        disks.append({"size_gb": size, "bus": bus})
    out["disks"] = disks

    nic = str(vm.get("nic_model", preset["nic_model"])).lower()
    if nic not in NIC_MODELS:
        raise SpecError(f"{name}: nic_model {nic!r} не из {NIC_MODELS}")
    out["nic_model"] = nic

    mode = str(vm.get("net_mode", preset.get("net_mode", "static"))).lower()
    if mode not in NET_MODES:
        raise SpecError(f"{name}: net_mode {mode!r} не из {NET_MODES}")
    out["net_mode"] = mode

    # Обратная совместимость со старым полем disk (глава 1, CLI)
    if "disk" in vm and vm["disk"] is not None:
        out["disks"][0]["size_gb"] = int(vm["disk"])
    return out


def normalize_spec(spec: dict) -> dict:
    """Валидация всей спецификации развёртывания (spec["vms"] + режим)."""
    vms = spec.get("vms") or []
    if not vms:
        raise SpecError("spec.vms пуст")
    names = [normalize_vm(vm) for vm in vms]
    if len({v["vm_name"] for v in names}) != len(names):
        raise SpecError("дубликаты имён ВМ в спецификации")
    mode = spec.get("mode", "adaptive")
    if mode not in ("adaptive", "fixed"):
        raise SpecError(f"режим {mode!r}: adaptive | fixed")
    return {"mode": mode, "vms": names}


def from_netbox_custom_fields(device: dict, vm_name: str) -> dict:
    """Профиль ВМ из custom fields устройства NetBox (слайд 07)."""
    cf = device.get("custom_fields") or {}
    vm = {
        "vm_name": vm_name,
        "role": (device.get("role") or {}).get("slug", "web") or "web",
        "cores": cf.get("vm_cores"),
        "memory": cf.get("vm_memory"),
        "nic_model": cf.get("nic_model") or "virtio",
        "net_mode": cf.get("net_mode") or "static",
    }
    disks = []
    if cf.get("vm_disk_gb"):
        disks.append({"size_gb": cf["vm_disk_gb"], "bus": cf.get("disk_bus") or "scsi"})
    if disks:
        vm["disks"] = disks
    return normalize_vm(vm)


def boot_disk_dev(vm: dict) -> str:
    """Устройство загрузочного (первого) диска: scsi/virtio -> /dev/sda, sata -> /dev/sda.

    virtio-blk в Debian виден как /dev/vda; virtio-scsi как /dev/sda. В PVE
    'virtio' = virtio-blk, 'scsi' = virtio-scsi, 'sata' = ahci (/dev/sda).
    """
    bus = vm["disks"][0]["bus"]
    return "/dev/vda" if bus == "virtio" else "/dev/sda"


def boot_disk_key(vm: dict) -> str:
    """Ключ конфигурации PVE загрузочного диска (scsi0 / sata0 / virtio0)."""
    bus = vm["disks"][0]["bus"]
    return f"{bus}0"
