# CSku — Chat Bot UMKM (stack lengkap)

Backup kode + skema DB untuk CSku (CS WhatsApp otomatis untuk UMKM). Clone repo ini
di server baru, isi dua secret, jalankan `scripts/deploy.sh` — stack jalan.

## Layanan

| Service | Container | Port (loopback) | Fungsi |
|---|---|---|---|
| `umkm-panel` | `umkm-panel` | 127.0.0.1:48330 | Panel admin / landing (`csku.sidajaya.shop`) |
| `umkm-engine` | `umkm-engine` | 127.0.0.1:48331 | Engine bot FastAPI (gate, kuota, balas AI) |
| `csku-bridge` | `csku-bridge` | 127.0.0.1:17913 | Jembatan Chatwoot ↔ engine |
| `mpwa-app` | `mpwa-app` | 127.0.0.1:54321 | Gateway WhatsApp (PHP, MPWA) |
| `mpwa-node` | `mpwa-node` | 127.0.0.1:54322 | Worker WhatsApp (Baileys) |
| `mpwa-db` | `mpwa-db` | internal 3306 | MySQL 8 — data MPWA |
| `pg` | — | internal 5432 | Postgres 16 — tabel CSku (chatdb) |

## Struktur

```
panel/     umkm-panel (FastAPI) — app/main.py, Dockerfile, requirements.txt
engine/    umkm-engine (FastAPI) — app/, tests-regress.sh
bridge/    csku-bridge — app.py
mpwa/      mpwa-uji — Dockerfile.php + src/ (Laravel + server.js)
db/        schema DB: mpwa.sql.gz (MySQL), panel-schema.sql.gz (SQLite), chatdb-schema.sql.gz (Postgres)
reference/ docker-compose asli dari VPS (untuk perbandingan)
scripts/   deploy.sh, sync-env.py
```

## Prasyarat

- Docker + Docker Compose v2
- Port 48330, 48331, 17913, 54321, 54322 bebas (semua bind ke 127.0.0.1)
- Untuk fitur AI: LiteLLM (`LITELLM_BASE`) dan kunci API di `engine/.env`
- Untuk fitur WA: scan QR dari panel setelah container jalan (sesi WA tidak ikut repo)

## Deploy

```bash
git clone https://github.com/anjarcg/csku.git
cd csku
cp .env.example .env
# isi PGPASSWORD dan MPWA_DB_PASS
./scripts/deploy.sh
```

`deploy.sh` akan: copy `.env.example` → `.env` tiap service, sinkronkan host DB ke
nama service compose (`pg`, `mpwa-db`), `npm install` + `composer install`,
build, dan `docker compose up -d`.

## Verifikasi

```bash
docker compose ps
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:48330/   # panel
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:48331/   # engine
```

## Secrets

Tidak ada secret di repo. File `.env` asli di VPS hanya ada di server (dan di backup
terenkripsi `envs.tar.gz.enc`). Daftar key ada di tiap `.env.example`.

## Catatan

- `mpwa/src/credentials/` (sesi WhatsApp) dan `node_modules/`, `vendor/` tidak diikutkan —
  di-install ulang saat deploy; WhatsApp perlu pairing ulang.
- Tabel Postgres CSku semuanya kosong saat backup (hanya skema) — dump ada di `db/chatdb-schema.sql.gz`.
- Repo **publik**: data pengguna, token sesi, nomor WA, dan sesi WhatsApp **tidak** disertakan — hanya skema DB. Backup data ada di repo backup terenkripsi terpisah.
- Diagram & konteks arsitektur: lihat `wiki/concepts/chat-umkm-bot.md` di repo Hermes.
