#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MODE="funnel"
SWITCH_ONLY=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode)
      MODE="${2:-}"
      shift 2
      ;;
    --switch-only)
      SWITCH_ONLY=1
      shift
      ;;
    -h|--help)
      echo "Kullanim: $0 [--mode funnel|serve] [--switch-only]"
      exit 0
      ;;
    *)
      echo "Bilinmeyen parametre: $1"
      exit 1
      ;;
  esac
done

if [[ "$MODE" != "funnel" && "$MODE" != "serve" ]]; then
  echo "Hata: --mode sadece 'funnel' veya 'serve' olabilir."
  exit 1
fi

configure_tailscale_mode() {
  echo "[TAILSCALE] Mevcut serve/funnel kurallari temizleniyor..."
  sudo tailscale funnel reset >/dev/null 2>&1 || true
  sudo tailscale serve reset >/dev/null 2>&1 || true

  if [[ "$MODE" == "funnel" ]]; then
    echo "[TAILSCALE] Funnel (herkese acik HTTPS + zorunlu web sifresi) aktif ediliyor..."
    if ! sudo tailscale funnel --bg 8080; then
      echo ""
      echo "[UYARI] Tailscale Funnel henuz Tailnet ayarlarinizda aktif degilse,"
      echo "yukarida Tailscale'in verdigi admin linkine tiklayip Funnel'i onaylayin"
      echo "ve ardindan su komutu tekrar calistirin:"
      echo "  $0 --mode funnel --switch-only"
      exit 1
    fi
  else
    echo "[TAILSCALE] Serve (sadece kendi Tailscale cihazlariniza HTTPS) aktif ediliyor..."
    sudo tailscale serve --bg 8080
  fi

  echo ""
  echo "=== TAILSCALE DURUMU ==="
  sudo tailscale serve status || true
  sudo tailscale funnel status || true
}

if [[ "$SWITCH_ONLY" -eq 1 ]]; then
  configure_tailscale_mode
  exit 0
fi

echo "[1/6] Sistem paketleri kontrol ediliyor..."
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv avahi-daemon curl

CURRENT_HOST="$(hostname)"
if [[ "$CURRENT_HOST" == "raspberrypi" ]]; then
  echo "[2/6] Hostname 'rpi4-espcam' olarak ayarlaniyor (mDNS icin)..."
  sudo hostnamectl set-hostname rpi4-espcam
  if grep -q "127.0.1.1" /etc/hosts; then
    sudo sed -i 's/^127\.0\.1\.1.*/127.0.1.1\trpi4-espcam/' /etc/hosts
  else
    echo -e "127.0.1.1\trpi4-espcam" | sudo tee -a /etc/hosts >/dev/null
  fi
fi
sudo systemctl enable --now avahi-daemon

echo "[3/6] Python sanal ortami hazirlaniyor..."
if [[ ! -d "$APP_DIR/.venv" ]]; then
  python3 -m venv "$APP_DIR/.venv"
fi
"$APP_DIR/.venv/bin/pip" install --upgrade pip
"$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt"

echo "[4/6] .env yapilandirmasi kontrol ediliyor..."
if [[ ! -f "$APP_DIR/.env" ]]; then
  cd "$APP_DIR"
  "$APP_DIR/.venv/bin/python" "$APP_DIR/config_env.py" --env-path "$APP_DIR/.env" --seed-path "$APP_DIR/.env.seed"
else
  echo "Mevcut .env korundu."
fi

echo "[5/6] systemd servisi kuruluyor (espcam-bridge.service)..."
SERVICE_USER="$(id -un)"
sudo tee /etc/systemd/system/espcam-bridge.service >/dev/null <<EOF
[Unit]
Description=ESP32-CAM Tailscale Secure Bridge
After=network-online.target tailscaled.service
Wants=network-online.target

[Service]
Type=simple
User=${SERVICE_USER}
WorkingDirectory=${APP_DIR}
EnvironmentFile=${APP_DIR}/.env
ExecStart=${APP_DIR}/.venv/bin/python ${APP_DIR}/app.py
Restart=always
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now espcam-bridge.service
sudo systemctl restart espcam-bridge.service

echo "[6/6] Tailscale kuruluyor / baglaniyor..."
if ! command -v tailscale >/dev/null 2>&1; then
  curl -fsSL https://tailscale.com/install.sh | sh
fi
sudo systemctl enable --now tailscaled

if ! sudo tailscale status >/dev/null 2>&1; then
  echo "Tailscale giris linki acilacak, tarayicidan onaylayin:"
  sudo tailscale up --hostname=rpi4-espcam
fi

configure_tailscale_mode

echo ""
echo "[TAMAM] Kurulum bitti! Servis durumu:"
sudo systemctl --no-pager --full status espcam-bridge.service | head -n 15
