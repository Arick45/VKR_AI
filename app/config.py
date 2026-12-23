"""Конфигурация контроллера: все параметры читаются из переменных окружения.

В docker compose переменные приходят из файла .env (env_file).
"""
import os


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name, str(default)))


def _slug(name: str) -> str:
    return "".join(c if c.isalnum() or c == "-" else "-" for c in name.lower()).strip("-")


class Config:
    # --- NetBox (источник истины) ---
    NETBOX_URL = os.environ.get("NETBOX_URL", "http://192.168.1.84:8000")
    NETBOX_TOKEN = os.environ.get("NETBOX_TOKEN", "")
    SITE_NAME = os.environ.get("SITE_NAME", "Lab")
    PREFIX = os.environ.get("PREFIX", "192.168.1.0/24")
    IPAM_FIRST = os.environ.get("IPAM_FIRST", "192.168.1.120")
    IPAM_LAST = os.environ.get("IPAM_LAST", "192.168.1.190")

    # --- Proxmox VE ---
    PROXMOX_HOST = os.environ.get("PROXMOX_HOST", "192.168.1.102")
    PROXMOX_PORT = _int("PROXMOX_PORT", 8006)
    PROXMOX_TOKEN_ID = os.environ.get("PROXMOX_TOKEN_ID", "root@pam!controller")
    PROXMOX_TOKEN_VALUE = os.environ.get("PROXMOX_TOKEN_VALUE", "")
    # Пароль root@pam: только для root-only операций (args у ВМ).
    # Токенам PVE запрещает args даже с privsep 0. В чат/репозиторий не пишем.
    PROXMOX_ROOT_PASSWORD = os.environ.get("PROXMOX_ROOT_PASSWORD", "")
    NODE = os.environ.get("NODE", "pve")
    STORAGE_VM = os.environ.get("STORAGE_VM", "local-lvm")
    BRIDGE = os.environ.get("BRIDGE", "vmbr0")
    DI_KERNEL = os.environ.get("DI_KERNEL", "/var/lib/vz/di/linux")
    DI_INITRD = os.environ.get("DI_INITRD", "/var/lib/vz/di/initrd.gz")

    # --- Сеть целевых ВМ ---
    GATEWAY = os.environ.get("GATEWAY", "192.168.1.254")
    NETMASK = os.environ.get("NETMASK", "255.255.255.0")
    DNS = os.environ.get("DNS", "192.168.1.254")

    # --- Контроллер ---
    CTRL_IP = os.environ.get("CTRL_IP", "192.168.1.84")
    CTRL_HTTP_PORT = _int("CTRL_HTTP_PORT", 8003)
    DEBIAN_MIRROR = os.environ.get("DEBIAN_MIRROR", "http://deb.debian.org/debian")

    # --- Параметры целевых ВМ ---
    VM_USER = os.environ.get("VM_USER", "deploy")
    VM_CORES = _int("VM_CORES", 2)
    VM_MEMORY = _int("VM_MEMORY", 2048)
    VM_DISK = _int("VM_DISK", 16)
    # SHA-512-хэш пароля deploy1234 (пароль только для консоли;
    # автоматизация ходит по SSH-ключу контроллера).
    VM_PASSWORD_HASH = os.environ.get(
        "VM_PASSWORD_HASH",
        "$6$1vrSoDOoamvMzIwC$U05NZl8LrSv.jP1KFt6K07kZMpv77DfKvmBTq0n7OlonH8ucscU1wytuYL7B48s7iDfk4/b0KxJciuHI94ZFE/",
    )

    # --- Служебное ---
    DATA_DIR = os.environ.get("DATA_DIR", "/data")
    TEMPORAL_ADDRESS = os.environ.get("TEMPORAL_ADDRESS", "temporal:7233")
    TASK_QUEUE = "deployment"
