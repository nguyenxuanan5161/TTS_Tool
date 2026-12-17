#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# One-shot VPS Setup Script for Vbee TTS Tool (ahntts.io.vn)
# Supported OS: Ubuntu 20.04 / 22.04 / 24.04 & Debian 11 / 12
# Usage: sudo bash deploy/setup-vps.sh [email-for-ssl]
# ==============================================================================

DOMAIN="ahntts.io.vn"
WWW_DOMAIN="www.ahntts.io.vn"
APP_DIR="/opt/vbee-tts-tool"
REPO_URL="${REPO_URL:-https://github.com/nguyenxuanan5161/TTS_Tool.git}"
SSL_EMAIL="${1:-}"

if [[ $EUID -ne 0 ]]; then
  echo "[ERROR] Vui lòng chạy script này với quyền root (sudo bash deploy/setup-vps.sh)."
  exit 1
fi

echo "==> [1/6] Cập nhật gói hệ thống & cài đặt công cụ cơ bản..."
apt-get update -y
apt-get install -y ca-certificates curl gnupg git nginx certbot python3-certbot-nginx ufw

echo "==> [2/6] Kiểm tra & cài đặt Docker..."
if ! command -v docker >/dev/null 2>&1; then
  curl -fsSL https://get.docker.com | sh
  systemctl enable --now docker
else
  echo "    Docker đã được cài đặt."
fi

echo "==> [3/6] Đồng bộ mã nguồn tại ${APP_DIR}..."
if [[ -d "${APP_DIR}/.git" ]]; then
  git -C "${APP_DIR}" pull origin main
else
  mkdir -p "$(dirname "${APP_DIR}")"
  git clone "${REPO_URL}" "${APP_DIR}"
fi

cd "${APP_DIR}"
mkdir -p data output logs temp

if [[ ! -f .env ]]; then
  cat <<'EOF' > .env
VBEE_HOST=0.0.0.0
VBEE_PORT=5055
VBEE_DEBUG=false
VBEE_OPEN_BROWSER=false
FFMPEG_PATH=
EOF
  echo "    Đã tạo file .env mặc định."
fi

echo "==> [4/6] Build & khởi chạy Docker container..."
docker compose up -d --build

echo "==> [5/6] Cấu hình Nginx cho ${DOMAIN}..."
cp "${APP_DIR}/deploy/nginx/ahntts.io.vn.conf" "/etc/nginx/sites-available/${DOMAIN}"
ln -sf "/etc/nginx/sites-available/${DOMAIN}" "/etc/nginx/sites-enabled/${DOMAIN}"
rm -f /etc/nginx/sites-enabled/default
nginx -t
systemctl enable --now nginx
systemctl reload nginx

# Mở cổng tường lửa UFW nếu đang bật
if ufw status | grep -q "Status: active"; then
  ufw allow 'Nginx Full' || true
fi

echo "==> [6/6] Cài đặt chứng chỉ SSL (Let's Encrypt) cho ${DOMAIN}..."
if [[ -n "${SSL_EMAIL}" ]]; then
  certbot --nginx -d "${DOMAIN}" -d "${WWW_DOMAIN}" --non-interactive --agree-tos -m "${SSL_EMAIL}" --redirect || \
    echo "[WARN] Certbot chưa cấp được SSL (hãy kiểm tra bản ghi DNS A của ${DOMAIN} đã trỏ đúng IP VPS chưa)."
else
  echo "    Chạy lệnh sau khi bạn đã trỏ DNS ${DOMAIN} về IP VPS:"
  echo "    sudo certbot --nginx -d ${DOMAIN} -d ${WWW_DOMAIN} --redirect"
fi

echo ""
echo "=================================================================="
echo "  HOÀN TẤT DEPLOY!"
echo "  - Website: http://${DOMAIN} (hoặc https://${DOMAIN} sau khi bật SSL)"
echo "  - Health : curl -s http://127.0.0.1:5055/health"
echo "  - Logs   : cd ${APP_DIR} && docker compose logs -f"
echo "=================================================================="
