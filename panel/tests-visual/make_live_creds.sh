#!/usr/bin/env bash
# Buat token uji LIVE di VPS dan tulis ke _creds.env (TIDAK dicetak ke layar).
#
# Membuat 3 token auth (merchant, merchant-kosong, admin) di DB panel PRODUKSI
# lewat `docker exec` (insert auth_tokens saja — operasi tambah, tidak mengubah
# data apa pun). Token dipakai harness (mode LIVE) untuk membuka halaman terautentikasi.
#
# Kredensial tidak pernah ditampilkan: ditulis langsung ke _creds.env (chmod 600).
set -euo pipefail
cd "$(dirname "$0")"

set -a; [ -f /opt/data/.env ] && . /opt/data/.env; set +a
SSH="ssh -p ${VPS_PORT} -i /opt/data/home/.ssh/id_ed25519 -o StrictHostKeyChecking=no root@38.253.224.31"

$SSH 'docker exec -i umkm-panel python3 -' > _creds.env <<'PY'
import secrets, sqlite3, datetime
db = sqlite3.connect("/data/panel.db")
db.row_factory = sqlite3.Row
now = datetime.datetime.now(datetime.timezone.utc).isoformat()

def pick(sql):
    r = db.execute(sql).fetchone()
    return r[0] if r else None

# merchant yang PUNYA nomor bot (isi lengkap), merchant tanpa nomor bot, dan admin
m_uid = pick("SELECT id FROM users WHERE is_admin=0 AND COALESCE(nomor_bot,'')<>'' ORDER BY id LIMIT 1")
k_uid = pick("SELECT id FROM users WHERE is_admin=0 AND COALESCE(nomor_bot,'')='' ORDER BY id LIMIT 1")
a_uid = pick("SELECT id FROM users WHERE is_admin=1 ORDER BY id LIMIT 1")

def mint(uid):
    if not uid:
        return ""
    t = secrets.token_urlsafe(32)
    db.execute("INSERT INTO auth_tokens (token, user_id, created_at) VALUES (?,?,?)", (t, uid, now))
    return t

m_tok, k_tok, a_tok = mint(m_uid), mint(k_uid), mint(a_uid)
db.commit()
db.close()
print("# dibuat: %s (jangan di-commit)" % now)
print("PANEL_TOKEN_MERCHANT=%s" % m_tok)
print("PANEL_TOKEN_ADMIN=%s" % a_tok)
print("PANEL_TOKEN_EMPTY=%s" % k_tok)
print("MERCHANT_UID=%s" % (m_uid or 0))
print("ADMIN_UID=%s" % (a_uid or 0))
PY

chmod 600 _creds.env
echo "creds OK -> $(pwd)/_creds.env ($(grep -c '=' _creds.env) baris, nilai tidak dicetak)"
echo "  merchant token: $([ -n "$(grep '^PANEL_TOKEN_MERCHANT=.' _creds.env)" ] && echo terisi || echo kosong)"
echo "  admin token   : $([ -n "$(grep '^PANEL_TOKEN_ADMIN=.' _creds.env)" ] && echo terisi || echo kosong)"