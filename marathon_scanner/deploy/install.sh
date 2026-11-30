#!/usr/bin/env bash
# Установка сканера фор Marathonbet на Linux-сервер (Ubuntu/Debian)
# Запуск: sudo bash install.sh
set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DST_DIR="/opt/marathon-scanner"
SERVICE_USER="scanner"

echo "==> Устанавливаю сканер из $SRC_DIR в $DST_DIR"

# 1. python + pip
if ! command -v python3 >/dev/null; then
    echo "==> Устанавливаю python3"
    apt-get update && apt-get install -y python3 python3-pip
fi

# 2. каталог
mkdir -p "$DST_DIR"
cp -v "$SRC_DIR"/*.py "$DST_DIR/"
cp -v "$SRC_DIR"/requirements.txt "$DST_DIR/"
cp -v "$SRC_DIR"/config.json "$DST_DIR/config.json" 2>/dev/null || true

# 3. зависимости (в системный python; на Ubuntu 24+ нужен --break-system-packages)
if pip3 install -r "$DST_DIR/requirements.txt" 2>/dev/null; then
    echo "==> зависимости установлены"
else
    pip3 install --break-system-packages -r "$DST_DIR/requirements.txt"
fi

# 4. пользователь-служба
if ! id "$SERVICE_USER" &>/dev/null; then
    useradd --system --create-home --shell /usr/sbin/nologin "$SERVICE_USER"
fi
chown -R "$SERVICE_USER":"$SERVICE_USER" "$DST_DIR"

# 5. systemd
cp -v "$SRC_DIR/deploy/marathon-scanner.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable marathon-scanner.service

echo
echo "Готово. Дальше:"
echo "  1) отредактируйте $DST_DIR/config.json (интервал, Telegram-бот)"
echo "  2) sudo systemctl start marathon-scanner"
echo "  3) журнал:   journalctl -u marathon-scanner -f"
echo "  4) дневные файлы: $DST_DIR/data/изменения_фор/ и $DST_DIR/data/результаты/"
