# Контроллер развёртывания неоднородной серверной инфраструктуры

Прототип практической части ВКР «Разработка метода автоматизации развёртывания
неоднородной серверной инфраструктуры на основе адаптивного планирования
и контроля выполнения операций».

Стек: **Temporal** (оркестрация, saga-компенсации) + **NetBox** (источник истины,
IPAM) + **Proxmox VE** (создание ВМ) + **Ansible** (конфигурация ролей).

## Архитектура

| Модуль | Назначение |
|---|---|
| `app/planner.py` | DAG операций; упорядочивание по восходящим рангам (SLR/HEFT, Топчуоглу 2002); c(v,u)=0 (один исполнитель) |
| `app/operations.py` | Формулы: E[T_i]=(tau+p·r)/(1−p); P_success (марковская модель); P_miss=1−coverage (тройка Хора) |
| `app/workflows.py` | Workflow Temporal; при сбое — saga-компенсации выполненных операций в обратном порядке |
| `app/activities.py` | Активности: NetBox (IPAM/DCIM), Proxmox (создание ВМ), Ansible, компенсации |
| `app/preseed_server.py` | HTTP :8003 — `GET /preseed/{vmid}.cfg` (автоустановка Debian 13), `GET /boot2disk/{vmid}` (сигнал завершения) |
| `app/metrics.py` | Журнал наблюдений `/data/metrics.json`: EMA длительности, частота сбоёв, покрытие предусловий → адаптивные оценки плана |
| `app/cli.py` | Команды: `check`, `seed`, `deploy`, `experiment`, `teardown` |

Docker compose: `postgres:16` + `temporalio/auto-setup:1.24.1` +
`temporalio/ui:2.32.0` (порт **8080**) + контроллер (порт **8003**).

## Зафиксированный стенд

| Компонент | Значение |
|---|---|
| Узел Proxmox | `pve`, 192.168.1.102, PVE 9.1.9, 24 vCPU, ~64 ГБ ОЗУ |
| Диски ВМ | `local-lvm` (LVM-thin, thin-pool `data`) |
| Файлы на хосте | `local` = /var/lib/vz (netboot-файлы debian-installer) |
| Сеть | мост `vmbr0`, 192.168.1.0/24, шлюз 192.168.1.254 |
| NetBox | http://192.168.1.84:8000 (LXC 103, v4.5) |
| Контроллер | тот же LXC 103; порты 8003 (HTTP) и 8080 (Temporal UI) |

## Предустановка (однократно)

### 1. На хосте pve (root@pve): netboot-файлы debian-installer

```bash
mkdir -p /var/lib/vz/di && cd /var/lib/vz/di
wget https://deb.debian.org/debian/dists/trixie/main/installer-amd64/current/images/netboot/netboot.tar.gz
tar xzf netboot.tar.gz
cp debian-installer/amd64/linux .
cp debian-installer/amd64/initrd.gz .
ls -l /var/lib/vz/di        # должны быть: linux, initrd.gz
```

Хранилища с `snippets` на стенде нет, поэтому cloud-init недоступен:
preseed отдаётся контроллером по HTTP, а ВМ грузит установщик напрямую
через qemu `-kernel/-initrd` (аргумент `args` в конфигурации ВМ).

### 2. На хосте pve: токен Proxmox для контроллера

```bash
pveum user token add root@pam controller --privsep 0
```

Сколько-значный UUID из вывода вставьте в `.env` → `PROXMOX_TOKEN_VALUE`
(вместе с `PROXMOX_TOKEN_ID=root@pam!controller`).

### 3. В NetBox (веб-интерфейс): новый API-токен

Старый токен, попадавший в переписку, отозвать: правый верхний угол →
профиль → **API Tokens** → **Delete**. Затем **Add**: ключ сгенерируется
автоматически, обязательно галка **Write enabled**. Ключ → `.env` →
`NETBOX_TOKEN`. Никуда больше (ни в чат, ни в git).

### 4. Убедиться, что NetBox жив после перезагрузки узла

```bash
curl -s http://192.168.1.84:8000/api/status/ | head -c 200
```

## Установка (внутри LXC 103)

```bash
# файлы попадают в LXC либо git clone, либо: pct push 103 файл /root/файл
cd /root/controller-temporal
cp .env.example .env
nano .env                      # вписать NETBOX_TOKEN и PROXMOX_TOKEN_VALUE
docker compose up -d --build   # postgres + temporal + ui + controller
docker compose ps
docker compose exec controller python -m app.cli check
docker compose exec controller python -m app.cli seed
```

`cli check` проверит: NetBox (и схему аутентификации Token/Bearer),
Proxmox (версию, узел, хранилище `local-lvm`, мост `vmbr0`), Temporal,
наличие обоих токенов. `cli seed` создаст в NetBox site, префикс
192.168.1.0/24, роли web/db, тип устройства и пометит занятые IP
(.84, .102, .254).

## Запуск

```bash
# развернуть одну ВМ (web-01, роль web = nginx):
docker compose exec controller python -m app.cli deploy --vms web-01:web

# развернуть неоднородный набор (web + db + узел Docker):
docker compose exec controller python -m app.cli deploy --vms web-01:web,db-01:db,mon-01:docker_host

# наблюдение за workflow (состояния, история, компенсации):
# http://192.168.1.84:8080

# серия экспериментальных прогонов (данные для главы 3):
docker compose exec controller python -m app.cli experiment --count 3 --role web

# полное удаление ВМ и её записей:
docker compose exec controller python -m app.cli teardown --name web-01
```

Пул IP для целевых ВМ: `IPAM_FIRST..IPAM_LAST` (по умолчанию
192.168.1.200–.219). Если DHCP роутера раздаёт динамические адреса
в этом диапазоне — поменяйте границы в `.env`.

Доступные роли (`playbooks/*.yml`): `web` — nginx, `db` — MariaDB,
`docker_host` — Docker, `postgres_host` — PostgreSQL. Пример
спецификации — `examples/deployment_example.json`.

## Формулы и данные для глав 2–3

| Что | Где | Что логируется |
|---|---|---|
| SLR / восходящие ранги | `app/planner.py` | `plan.summary()`: order, ranks, slr |
| E[T_i] | `app/operations.py::expected_duration` | `expected_s` в каждой записи |
| P_success (марк.) | `app/operations.py::p_success` | `plan.p_success.total/per_op` |
| P_miss (Хор) | `app/operations.py::p_miss` + `coverage` в `metrics.py` | `plan.p_miss`, покрытие предусловий |
| Факт. длительности | workflow → `record_metrics` | `/data/metrics.json` |
| Серия прогонов | `cli experiment` | `/data/experiment.json` (план/факт, SLR, точность) |

Сага-компенсации: `create_vm`→`remove_vm`, `create_device_record`→`remove_device`,
`allocate_ip`→`release_ip`, `finalize_device`→`mark_device_failed`.

## Доступ к целевым ВМ

- Пользователь `deploy`, пароль по умолчанию `deploy1234` (консоль).
- Ansible ходит по SSH-ключу контроллера (`data/ssh/id_ed25519`),
  который автоматически внедряется через preseed.
- Смена пароля: `openssl passwd -6 'пароль'` → раскомментировать
  `VM_PASSWORD_HASH` в `.env` (каждый `$` экранировать как `$$`).

## Безопасность

- `.env` и `data/` (SSH-ключи, метрики) в `.gitignore`/`.dockerignore` —
  в git и в образ они не попадают.
- Токены NetBox и Proxmox хранятся только в `.env`. Не коммитить,
  не присылать в чат.
- Рекомендация: репозиторий на GitHub — **Private** (внутри адреса стенда).

## Troubleshooting

| Симптом | Что смотреть |
|---|---|
| `cli check`: NetBox 401/403 | токен в `.env`, галка Write enabled при создании |
| `cli check`: Proxmox недоступен | токен `pveum`, `PROXMOX_TOKEN_ID` должен быть `root@pam!controller` |
| ВМ висит в установщике | `docker compose logs controller`; `qm config <vmid>` (строка `args`); `ls data/signals/` |
| Установка не начинается | `ls -l /var/lib/vz/di` на pve; в `args` пути должны совпадать |
| Порт 8080/8003 занят | сменить маппинг в `docker-compose.yml` |
| Ansible: unreachable | IP/сеть в preseed, `ping <ip>` из LXC, ключ в `data/ssh` |
| Конфликт IP | проверить диапазон DHCP роутера, изменить `IPAM_FIRST/IPAM_LAST` |
| 404 на deb.debian.org | проверить актуальный путь netboot для trixie |

## Публикация в GitHub

Репозиторий уже инициализирован (ветка `main`, первый коммит).

1. github.com → **New repository** → имя `controller-temporal`, **Private**,
   без README/.gitignore (они уже есть).
2. На своей машине, в папке проекта:

```bash
git remote add origin git@github.com:ВАШ_ЛОГИН/controller-temporal.git
# или: git remote add origin https://github.com/ВАШ_ЛОГИН/controller-temporal.git
git push -u origin main
```

3. В LXC 103: `git clone ...` — и дальше по разделу «Установка».
