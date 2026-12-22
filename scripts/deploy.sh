#!/usr/bin/env bash
# Deploy CSku dari hasil git clone. Jalankan dari root repo: ./scripts/deploy.sh
set -euo pipefail
cd "$(dirname "$0")/.."

if [ ! -f .env ]; then
  cp .env.example .env
  echo "Isi PGPASSWORD dan MPWA_DB_PASS di .env, lalu jalankan ulang: ./scripts/deploy.sh"
  exit 1
fi
if grep -qE '^(PGPASSWORD|MPWA_DB_PASS)=$' .env; then
  echo "ERROR: PGPASSWORD / MPWA_DB_PASS di .env masih kosong."
  exit 1
fi

for f in panel/.env engine/.env bridge/.env mpwa/src/.env; do
  [ -f "$f" ] || cp "$f.example" "$f"
done

python3 scripts/sync-env.py

docker compose build
docker compose run --rm --entrypoint sh mpwa-node -c "npm install --omit=dev"
docker compose run --rm --entrypoint sh mpwa-app -c "composer install --no-dev --optimize-autoloader --no-interaction || true"
docker compose up -d
docker compose ps
