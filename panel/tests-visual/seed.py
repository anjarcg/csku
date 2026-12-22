"""Seed DB panel terisolasi untuk uji visual (TIDAK menyentuh produksi).

Dipakai oleh runner.py. Alur:
  1. DATA_DIR -> /out/.data (volume uji, bukan /data produksi).
  2. Netralkan kredensial Postgres/MPWA lewat env supaya import & init_db panel
     tidak pernah membuka koneksi ke database produksi (port mati = gagal cepat).
  3. Import `app.main` (kode panel APA ADANYA) lalu init_db() -> schema lengkap
     + paket seed dibangun di SQLite uji.
  4. Tambah user (merchant lengkap, merchant kosong, admin) + token sesi.

Jalankan langsung:  DATA_DIR=/out/.data python3 seed.py
"""
import hashlib
import os
import secrets
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

import settings


def _neutralize_external() -> None:
    """Pastikan proses seed tak menyentuh Postgres/MPWA/WAHA produksi."""
    os.environ["DATA_DIR"] = settings.DATA_DIR
    os.environ["PG_DSN"] = ""
    os.environ["PGHOST"] = "127.0.0.1"
    os.environ["PGPORT"] = "1"          # port mati -> gagal cepat, bukan menggantung
    os.environ.pop("PGDATABASE", None)
    os.environ.pop("PGUSER", None)
    os.environ.pop("PGPASSWORD", None)
    os.environ["MPWA_BASE"] = "http://127.0.0.1:1"
    os.environ["MPWA_MYSQL_HOST"] = "127.0.0.1"
    os.environ["MPWA_MYSQL_PORT"] = "1"
    os.environ["WAHA_BASE"] = "http://127.0.0.1:1"
    os.environ.pop("ADMIN_USERNAME", None)
    os.environ.pop("ADMIN_PASSWORD", None)


def hash_password(password: str, salt: str | None = None):
    """Replika persis main.hash_password (pbkdf2_hmac sha256, 200k iterasi)."""
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), 200_000)
    return salt, dk.hex()


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def seed() -> dict:
    _neutralize_external()
    os.makedirs(settings.DATA_DIR, exist_ok=True)
    if settings.APP_DIR not in sys.path:
        sys.path.insert(0, settings.APP_DIR)

    import app.main as panel  # noqa: E402  (kode panel apa adanya)
    panel.init_db()           # schema + paket seed -> SQLite uji

    now = datetime.now(timezone.utc)
    jauh = _iso(now + timedelta(days=3650))
    trial = _iso(now + timedelta(hours=24))
    merchant_pw, admin_pw = "UjiMerchant123", "UjiAdmin123"

    with sqlite3.connect(panel.DB_PATH) as c:
        c.row_factory = sqlite3.Row

        # 1) merchant LENGKAP (punya nomor bot + data toko + langganan aktif)
        m_salt, m_dk = hash_password(merchant_pw)
        c.execute(
            "INSERT INTO users (username, password_hash, salt, created_at, trial_expires_at,"
            " langganan_expires_at, merchant_session, nomor_bot, nomor_admin, nama_merchant,"
            " link_spreadsheet, is_admin, aktif, onboarding_step)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,0,1,4)",
            ("merchant_uji", m_dk, m_salt, _iso(now), trial, jauh,
             "628111000001", "628111000001", "628111000002",
             "Toko Uji Visual", "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456"),
        )
        m_uid = c.execute("SELECT id FROM users WHERE username='merchant_uji'").fetchone()[0]

        # 2) merchant KOSONG (state awal: belum sambung, belum ada data)
        k_salt, k_dk = hash_password(merchant_pw)
        c.execute(
            "INSERT INTO users (username, password_hash, salt, created_at, trial_expires_at,"
            " is_admin, aktif, onboarding_step) VALUES (?,?,?,?,?,0,1,0)",
            ("merchant_baru_uji", k_dk, k_salt, _iso(now), trial),
        )
        k_uid = c.execute("SELECT id FROM users WHERE username='merchant_baru_uji'").fetchone()[0]

        # 3) admin
        a_salt, a_dk = hash_password(admin_pw)
        c.execute(
            "INSERT INTO users (username, password_hash, salt, created_at, trial_expires_at,"
            " langganan_expires_at, is_admin, aktif) VALUES (?,?,?,?,?,?,1,1)",
            ("admin_uji", a_dk, a_salt, _iso(now), jauh, jauh),
        )
        a_uid = c.execute("SELECT id FROM users WHERE username='admin_uji'").fetchone()[0]

        # 4) token sesi (cookie panel_token)
        m_tok, k_tok, a_tok = (secrets.token_urlsafe(32) for _ in range(3))
        for tok, uid in ((m_tok, m_uid), (k_tok, k_uid), (a_tok, a_uid)):
            c.execute("INSERT INTO auth_tokens (token, user_id, created_at) VALUES (?,?,?)",
                      (tok, uid, _iso(now)))

        # 5) langganan aktif utk merchant lengkap -> halaman langganan berisi
        pkg = c.execute("SELECT id FROM paket WHERE kode='toko'").fetchone()
        if pkg:
            c.execute(
                "INSERT INTO langganan (user_id, paket_id, status, sumber, mulai_at, berakhir_at,"
                " nominal, mata_uang, catatan, dibuat_at, diperbarui_at)"
                " VALUES (?,?,'aktif','manual',?,?,?, 'IDR','seed uji',?,?)",
                (m_uid, pkg[0], _iso(now), jauh, 499000, _iso(now), _iso(now)))

        # 6) riwayat pembayaran (2 baris: diterima + menunggu)
        c.execute(
            "INSERT INTO pembayaran (user_id, kode_pembayaran, metode, nominal, status,"
            " dibuat_at) VALUES (?,?,?,?, 'diterima', ?)",
            (m_uid, "INV-UJI-0001", "transfer_manual", 499000, _iso(now)))
        c.execute(
            "INSERT INTO pembayaran (user_id, kode_pembayaran, metode, nominal, status,"
            " dibuat_at) VALUES (?,?,?,?, 'menunggu', ?)",
            (m_uid, "INV-UJI-0002", "transfer_manual", 299000, _iso(now)))
        c.commit()

    return {
        "db": panel.DB_PATH,
        "merchant": {"username": "merchant_uji", "password": merchant_pw,
                     "token": m_tok, "uid": m_uid,
                     "empty_token": k_tok, "empty_uid": k_uid},
        "merchant_empty": {"token": k_tok, "uid": k_uid},
        "admin": {"username": "admin_uji", "password": admin_pw, "token": a_tok, "uid": a_uid},
    }


if __name__ == "__main__":
    k = seed()
    print("SEED OK db=%s merchant_uid=%s admin_uid=%s" % (
        k["db"], k["merchant"]["uid"], k["admin"]["uid"]))