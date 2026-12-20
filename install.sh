#!/bin/bash
# Установка контроллера развёртывания внутри LXC (где уже есть Docker).
set -euo pipefail
cd "$(dirname "$0")"

command -v docker >/dev/null 2>&1 || { echo "ОШИБКА: docker не найден"; exit 1; }
docker compose version >/dev/null 2>&1 || { echo "ОШИБКА: docker compose (plugin) не найден"; exit 1; }

if [ ! -f .env ]; then
  cp .env.example .env
  echo "Создан .env из шаблона."
  echo "Откройте его и введите ТОКЕНЫ:   nano .env"
  echo "После этого повторно запустите:  ./install.sh"
  exit 0
fi

docker compose up -d --build
echo "Ждём 25 секунд, пока Temporal поднимается..."
sleep 25
docker compose ps
docker compose exec controller python -m app.cli check
echo
echo "Дальше:  docker compose exec controller python -m app.cli seed"
