#!/usr/bin/env bash
# Harness uji visual panel umkmku — dijalankan DI VPS (read-only ke produksi).
#
# Snapshot kode panel -> ./app (untuk COPY ke image) lalu jalankan Chrome headless
# dari container sekali-pakai. Hasil (PNG + report.html + results.json) tertulis ke
# ./out di folder ini.
#
# MODE:
#   local    (default) uji container produksi  http://umkm-panel:8000   [jaringan umkm-panel_default]
#   public             uji permukaan publik     https://umkmku.sidajaya.shop
#   isolated           jalankan server SALINAN + DB seed di dalam container
#                      (cakupan penuh termasuk halaman admin, tanpa menyentuh produksi)
#
# Pemakaian:  bash run_visual.sh   |   MODE=isolated bash run_visual.sh   |   STRICT_AXE=1 bash run_visual.sh
set -euo pipefail
cd "$(dirname "$0")"

IMAGE="${IMAGE:-umkm-visual-harness:latest}"
BASE_IMAGE="${BASE_IMAGE:-mcr.microsoft.com/playwright/python:v1.48.0-jammy}"
PANEL_DIR="${PANEL_DIR:-/opt/umkm-panel}"
MODE="${MODE:-local}"
NETWORK="umkm-panel_default"

echo "== snapshot aplikasi (read-only) dari ${PANEL_DIR}/app =="
rm -rf app
mkdir -p app
tar -C "${PANEL_DIR}/app" \
    --exclude='__pycache__' --exclude='backups' --exclude='*.bak*' --exclude='*.pre-deploy*' \
    -cf - . | tar -C app -xf -
cp "${PANEL_DIR}/requirements.txt" requirements-panel.txt
echo "   templates: $(ls app/templates/*.html | wc -l), main.py: $(wc -c < app/main.py) byte"

case "$MODE" in
  public)   BASE_URL="https://umkmku.sidajaya.shop" ;;
  local)    BASE_URL="http://umkm-panel:8000" ;;
  isolated) BASE_URL="http://127.0.0.1:8099" ;;
  *)        BASE_URL="$MODE" ;;
esac

echo "== build image ${IMAGE} (basis: ${BASE_IMAGE}) =="
docker build -q --build-arg BASE_IMAGE="${BASE_IMAGE}" -t "${IMAGE}" . >/dev/null

rm -rf out
mkdir -p out out/screenshots

# Token mode LIVE (dibuat di VPS) — dimuat bila ada, tanpa mencetak nilainya.
CRED_ENV=()
if [ -f _creds.env ]; then
  set -a; . ./_creds.env; set +a
  CRED_ENV=(-e "PANEL_TOKEN_MERCHANT=${PANEL_TOKEN_MERCHANT:-}"
            -e "PANEL_TOKEN_ADMIN=${PANEL_TOKEN_ADMIN:-}"
            -e "PANEL_TOKEN_EMPTY=${PANEL_TOKEN_EMPTY:-}"
            -e "MERCHANT_UID=${MERCHANT_UID:-0}"
            -e "ADMIN_UID=${ADMIN_UID:-0}")
fi

echo "== jalankan harness — BASE_URL=${BASE_URL} (jaringan ${NETWORK}) =="
docker run --rm \
  --name umkm-visual-tests \
  --network "${NETWORK}" \
  -e BASE_URL="${BASE_URL}" \
  -e APP_DIR=/app \
  -e DATA_DIR=/out/.data \
  -e OUT_DIR=/out \
  -e AXE_PATH=/opt/harness/vendor/axe.min.js \
  -e STRICT_AXE="${STRICT_AXE:-0}" \
  -e ONLY="${ONLY:-}" \
  "${CRED_ENV[@]}" \
  -v "$(pwd)":/opt/harness \
  -w /opt/harness \
  "${IMAGE}" \
  bash -lc "python3 run_visual.py && python3 report.py && python3 assert_regress.py"

echo
echo "== selesai =="
echo "  laporan : $(pwd)/out/report.html"
echo "  ringkas : $(pwd)/out/summary.json"
echo "  gambar  : $(pwd)/out/screenshots/  ($(ls out/screenshots 2>/dev/null | wc -l) berkas)"