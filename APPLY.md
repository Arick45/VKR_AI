# VKR deploy-controller v2 — применение и эксплуатация

Хост: CT103 «Netbox» (Debian 12, IP 192.168.1.84), каталог `/root/VKR_AI`.
Стек: NetBox 4.5 (:8000), Temporal + UI (:8080), контроллер (:8003),
новое — веб-приложение управления (:8004).

## Что нового в v2 (сверка с презентацией)

- **Веб-приложение** (слайды 05/08): FastAPI-сервис `webui` на порту 8004.
  Форма развёртывания: несколько ВМ, у каждой — роль, vCPU, ОЗУ, 1–4 диска
  (шины scsi/sata/virtio), модель NIC (virtio/e1000), сеть static/dhcp;
  режим adaptive/fixed. Список заданий с живым прогрессом по «шкале
  прогресса» (веса этапов ω = E[T]/ΣE[T], слайды 10–11), отмена задания
  (saga-откат). REST: `/api/deployments`, `/api/stages`, `/api/netbox/devices`,
  `/api/docs`.
- **Разные модели развёртки ВМ** (слайд 07): мультидиски с разными шинами
  (загрузочный — первый; preseed целится в /dev/sda или /dev/vda по шине),
  NIC virtio/e1000.
- **DHCP** (по запросу): `net_mode=dhcp` — адрес ВМ выдаёт DHCP, при первой
  загрузке systemd-юнит `report-ip.service` сообщает его контроллеру
  (`/report-ip/{vmid}?ip=`), этап `resolve_ip` регистрирует фактический
  адрес в NetBox (primary IP + интерфейс).
- **Синхронизация из NetBox** (слайды 04/07): кнопка в UI подтягивает профиль
  из custom fields устройства (vm_cores, vm_memory, vm_disk_gb, disk_bus,
  nic_model, net_mode).
- **Адаптация: безопасный повтор** (слайды 06/10): RetryPolicy до 3 попыток
  для boot_from_disk, resolve_ip, verify_ping, wait_ssh, verify_network,
  run_ansible; детерминированные ошибки сразу откатываются saga.
- **Fixed-baseline** (слайд 10, глава 3): режим `fixed` — жёсткая
  последовательная цепочка без волн и повторов. Сравнение:
  `python -m app.cli experiment --count 3 --compare`.
- **Отчёт о развёртывании** (принцип 6): `/data/reports/<vm>.json|.md` —
  этапы с план/факт, профиль, адрес.
- **NetworkX** — DAG в планировщике (заявлен в стеке ВКР).

Ранее в v1: фикс 501, лимит 20 мин, boot_from_disk, mark_device_active,
verify_ping/wait_ssh/verify_network/run_ansible, saga-компенсации.

## Применение

```bash
cd /root/VKR_AI
docker compose up -d --build controller webui
docker compose logs -f webui       # ждать "Uvicorn running on ...:8004"
docker compose logs -f controller  # ждать "Worker запущен"
```

CLI работает как раньше (плюс `--mode fixed`):

```bash
docker compose exec controller python -m app.cli check
docker compose exec controller python -m app.cli deploy --vms web-11:web
```

## Приёмочные тесты

1. Открыть `http://192.168.1.84:8004` — форма + список заданий.
2. Тест static: одна ВМ, роль web, 1 диск scsi — все этапы до active в NetBox.
3. Тест DHCP+неоднородность: ВМ с 2–3 дисками (scsi/virtio/sata), NIC e1000,
   сеть DHCP — этап resolve_ip ловит адрес от report-ip.service и пишет в NetBox.
4. Отмена задания — saga-компенсации (ВМ и IP освобождаются).
5. `experiment --count 3 --compare` — таблица adaptive vs fixed для главы 3.

## Границы реализации (слайд 11)

Terraform-исполнитель (используется PVE API напрямую), PXE/TFTP (прямая
загрузка ядра d-i + preseed по HTTP), PostgreSQL вместо SQLite (слой
`app/storage.py` изолирован — замена в одном модуле).
