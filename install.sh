#!/bin/bash
# ─────────────────────────────────────────────────────────────
# Установщик ZOTA SmartSE → MQTT bridge как systemd-сервиса.
# Запускать НА Wirenboard (или любой Debian/Ubuntu c systemd) под root:
#
#   sudo bash install.sh
#
# Скрипт:
#   1) создаёт пользователя zota (системного)
#   2) копирует bridge + клиент в /opt/zota-bridge/
#   3) ставит venv и paho-mqtt
#   4) кладёт env-шаблон в /etc/zota/ (НЕ перезаписывает существующий)
#   5) ставит systemd unit, включает и стартует
# ─────────────────────────────────────────────────────────────
set -euo pipefail

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
DEST_DIR="/opt/zota-bridge"
ENV_FILE="/etc/zota/zota-mqtt-bridge.env"
UNIT_FILE="/etc/systemd/system/zota-mqtt-bridge.service"

echo "=== ZOTA SmartSE → MQTT bridge installer ==="
echo "Source : $SRC_DIR"
echo "Dest   : $DEST_DIR"
echo

if [ "$EUID" -ne 0 ]; then
  echo "ERROR: запускай под root (sudo bash install.sh)"
  exit 1
fi

# ── 1) пользователь zota ──
if ! id -u zota >/dev/null 2>&1; then
  echo "→ Создаю системного пользователя 'zota'"
  useradd --system --no-create-home --shell /usr/sbin/nologin zota
else
  echo "✓ пользователь zota уже есть"
fi

# ── 2) каталог и файлы ──
echo "→ Копирую bridge в $DEST_DIR"
mkdir -p "$DEST_DIR"
for f in zota_mqtt_bridge.py zota_lan_client.py zota-mqtt-bridge.env; do
  install -m 644 "$SRC_DIR/$f" "$DEST_DIR/$f"
done
chown -R zota:zota "$DEST_DIR"

# ── 3) venv + paho-mqtt ──
# На Debian trixie/Bookworm pip блокирует установку в системный Python
# (PEP 668, externally-managed-environment). Поэтому используем venv —
# там pip работает свободно. Но сам venv требует пакет python3-venv,
# а paho-mqtt можно поставить и системно (python3-paho-mqtt) как fallback.
PAHO_OK=0
if [ ! -d "$DEST_DIR/venv" ]; then
  echo "→ Создаю venv ($DEST_DIR/venv)"
  # python3-venv нужен для модуля venv; ставим если отсутствует.
  if ! python3 -c "import venv" >/dev/null 2>&1; then
    echo "→ Ставлю python3-venv (нужен для venv)"
    apt-get install -y python3-venv >/dev/null 2>&1 || true
  fi
  python3 -m venv "$DEST_DIR/venv" || true
fi
if [ -x "$DEST_DIR/venv/bin/pip" ]; then
  echo "→ Ставлю paho-mqtt в venv"
  # venv изолирован от PEP 668, --break-system-packages для надёжности.
  "$DEST_DIR/venv/bin/pip" install --quiet --upgrade --break-system-packages paho-mqtt \
    && PAHO_OK=1
fi
if [ "$PAHO_OK" -ne 1 ]; then
  echo "→ venv не получился — ставлю системный python3-paho-mqtt"
  apt-get install -y python3-paho-mqtt
  # сервис будет запускаться системным python3 (см. .service ExecStart)
  rm -rf "$DEST_DIR/venv"
fi

# ── 4) env-файл ──
mkdir -p /etc/zota
if [ ! -f "$ENV_FILE" ]; then
  echo "→ Кладу env-шаблон в $ENV_FILE (отредактируй под свой котёл!)"
  install -m 644 -o root -g root "$SRC_DIR/zota-mqtt-bridge.env" "$ENV_FILE"
  chmod 600 "$ENV_FILE"     # там serial/password котла — не для чужих глаз
else
  echo "✓ env-файл $ENV_FILE уже есть — не трогаю (сохранил твой конфиг)"
fi

# ── 5) systemd unit ──
echo "→ Устанавливаю systemd unit"
install -m 644 "$SRC_DIR/zota-mqtt-bridge.service" "$UNIT_FILE"
systemctl daemon-reload

echo
echo "=== Установка завершена. ==="
echo
echo "Шаг 1. Отредактируй конфиг:"
echo "   sudo nano $ENV_FILE"
echo "   → проверь ZOTA_BOILER_IP, ZOTA_SERIAL, ZOTA_PASSWORD, ZOTA_MODEL"
echo
echo "Шаг 2. Запусти и проверь:"
echo "   sudo systemctl enable --now zota-mqtt-bridge"
echo "   sudo systemctl status zota-mqtt-bridge"
echo "   sudo journalctl -u zota-mqtt-bridge -f"
echo
echo "Шаг 3. Проверь топики в Wirenboard (mosquitto_sub):"
echo "   mosquitto_sub -h 127.0.0.1 -t '/devices/zota_smartse/#' -v"
echo
echo "Управление котлом (примеры):"
echo "   mosquitto_pub -h 127.0.0.1 -t '/devices/zota_smartse/controls/pump1/on' -m 'off'"
echo "   mosquitto_pub -h 127.0.0.1 -t '/devices/zota_smartse/controls/setp_water/on' -m '55'"
echo
echo "Обновить код позже: повтори sudo bash install.sh (env-файл НЕ затрётся)."
