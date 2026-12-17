#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# Quick Update Script for VPS (pull latest from GitHub & rebuild container)
# ==============================================================================

APP_DIR="${APP_DIR:-/opt/vbee-tts-tool}"
BRANCH="${BRANCH:-main}"

cd "${APP_DIR}"

echo "==> [1/3] Kéo code mới nhất từ nhánh ${BRANCH}..."
git fetch origin "${BRANCH}"
git checkout "${BRANCH}"
git pull --ff-only origin "${BRANCH}"

echo "==> [2/3] Rebuild và khởi động lại Docker container..."
docker compose up -d --build

echo "==> [3/3] Dọn image Docker cũ không dùng..."
docker image prune -f

echo "==> Kiểm tra health..."
sleep 3
curl -fsS http://127.0.0.1:5055/health && echo ""
echo "Cập nhật thành công!"
