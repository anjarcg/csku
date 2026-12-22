"""Panel Merchant - self-service multi-merchant untuk chatbot WhatsApp UMKM.

Fitur:
- Daftar (uji coba gratis 1 hari) + login
- Dashboard: nama merchant, nomor admin, nomor bot, link spreadsheet -> tabel wa_merchant
- Sambungkan session WhatsApp bot di WAHA (QR / kode pairing)

Semua koneksi rahasia dibaca dari environment, tidak pernah dicetak ke log.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import sqlite3
from datetime import datetime, timedelta, timezone

import httpx
import psycopg
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", "/data")
DB_PATH = os.path.join(DATA_DIR, "panel.db")

WAHA_BASE = os.environ.get("WAHA_BASE", "http://waha:3000").rstrip("/")
WAHA_KEY = os.environ.get("WAHA_API_KEY", "")
MPWA_BASE = os.environ.get("MPWA_BASE", "http://mpwa-app").rstrip("/")
MPWA_API_KEY = os.environ.get("MPWA_API_KEY", "")
WA_GATEWAY = os.environ.get("WA_GATEWAY", "mpwa").strip().lower()  # mpwa | waha
PG_DSN = os.environ.get("PG_DSN", "")
TRIAL_HOURS = int(os.environ.get("TRIAL_HOURS", "24"))

# -- GoPay Gateway (FULL-QRIS) -----------------------------------------------
GOPAY_GATEWAY_URL = os.environ.get("GOPAY_GATEWAY_URL", "http://gopay-gateway:3000").rstrip("/")
# API key untuk gateway azmi2409 — header X-Api-Key (fallback GATEWAY_API_KEY)
GOPAY_API_KEY = (os.environ.get("GOPAY_API_KEY", "") or os.environ.get("GATEWAY_API_KEY", "") or os.environ.get("API_KEY", "")).strip()
GOPAY_WEBHOOK_SECRET = (os.environ.get("GOPAY_WEBHOOK_SECRET", "") or os.environ.get("WEBHOOK_SECRET_KEY", "")).strip()

# -- RajaOngkir (Shipping Cost V2) -------------------------------------------
RAJAONGKIR_API_KEY = os.environ.get("RAJAONGKIR_API_KEY", "").strip()
RAJAONGKIR_BASE_URL = os.environ.get("RAJAONGKIR_BASE_URL", "https://rajaongkir.komerce.id/api/v1").rstrip("/")
RAJAONGKIR_COURIERS = ["jne","sicepat","jnt","pos","tiki","anteraja","ninja","lion","sap","ide","ncs","rex","rpx","sentral","star","wahana","dse","spx"]
COURIER_LABELS = {"jne": "JNE", "sicepat": "SiCepat", "jnt": "J&T", "pos": "POS Indonesia", "tiki": "TIKI", "anteraja": "AnterAja", "ninja": "Ninja Xpress", "lion": "Lion Parcel", "sap": "SAP Express", "ide": "ID Express", "ncs": "NCS", "rex": "REX", "rpx": "RPX", "sentral": "Sentral Cargo", "star": "Star Cargo", "wahana": "Wahana", "dse": "21 Express", "spx": "SPX Express"}

app = FastAPI(title="Panel Merchant")
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))


# ---------------------------------------------------------------- utilitas
def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), 200_000)
    return salt, dk.hex()


def norm_phone(raw: str) -> str:
    """'0812-3456' / '+62 812' / '812' -> '62812...'. Kosong bila tidak valid."""
    digits = re.sub(r"\D", "", raw or "")
    if not digits:
        return ""
    if digits.startswith("0"):
        digits = "62" + digits[1:]
    elif digits.startswith("8"):
        digits = "62" + digits
    return digits if len(digits) >= 10 else ""


def sheet_id(raw: str) -> str:
    """Ekstrak ID spreadsheet dari URL Google Sheets, atau pakai apa adanya bila sudah ID."""
    raw = (raw or "").strip()
    m = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]{10,})", raw)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{10,}", raw):
        return raw
    return ""


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    with db() as c:
        c.execute(
            """CREATE TABLE IF NOT EXISTS users (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   username TEXT UNIQUE NOT NULL,
                   password_hash TEXT NOT NULL,
                   salt TEXT NOT NULL,
                   created_at TEXT NOT NULL,
                   trial_expires_at TEXT NOT NULL,
                   merchant_session TEXT
               )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS auth_tokens (
                   token TEXT PRIMARY KEY,
                   user_id INTEGER NOT NULL,
                   created_at TEXT NOT NULL
               )"""
        )
        c.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        # migrasi kolom baru untuk DB yang sudah ada
        kolom = {r[1] for r in c.execute("PRAGMA table_info(users)")}
        for nama, deklarasi in (("langganan_expires_at", "TEXT"),
                                ("is_admin", "INTEGER DEFAULT 0"),
                                ("aktif", "INTEGER DEFAULT 1")):
            if nama not in kolom:
                c.execute(f"ALTER TABLE users ADD COLUMN {nama} {deklarasi}")
        for k, v in SETTING_DEFAULT.items():
            c.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))
        _ensure_payg_schema(c)
    init_db_fase1()
    bootstrap_admin()


SETTING_DEFAULT = {
    "engine_active": "n8n",
    "engine_fastapi_url": "http://umkm-engine:8000/webhook/chat-mpwa-umkm",
    "nama_paket": "Paket UMKM",
    "harga_langganan": "50000",
    "masa_langganan_hari": "30",
    "mata_uang": "Rp",
    "nama_bank": "BCA",
    "nomor_rekening": "1234567890",
    "atas_nama": "PT Sidajaya Digital",
    "kontak_bantuan": "081234567890",
    "jam_layanan": "09.00-21.00 WIB",
}


def get_settings() -> dict:
    out = dict(SETTING_DEFAULT)
    with db() as c:
        for r in c.execute("SELECT key, value FROM settings"):
            out[r["key"]] = r["value"]
    return out


def set_setting(kunci: str, nilai: str) -> None:
    with db() as c:
        c.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (kunci, nilai),
        )


def bootstrap_admin() -> None:
    """Buat akun admin awal dari environment bila belum ada (tanpa password hardcoded)."""
    au = os.environ.get("ADMIN_USERNAME", "").strip().lower()
    ap = os.environ.get("ADMIN_PASSWORD", "")
    if not au or not ap:
        return
    with db() as c:
        if c.execute("SELECT 1 FROM users WHERE username = ?", (au,)).fetchone():
            return
        salt, dk = hash_password(ap)
        jauh = (datetime.now(timezone.utc) + timedelta(days=3650)).isoformat()
        c.execute(
            "INSERT INTO users (username, password_hash, salt, created_at, trial_expires_at,"
            " langganan_expires_at, is_admin, aktif) VALUES (?, ?, ?, ?, ?, ?, 1, 1)",
            (au, dk, salt, now_iso(), jauh, jauh),
        )


@app.on_event("startup")
def _startup() -> None:
    init_db()
    # FIX akar 2026-10-03: heal drift wa_merchant vs panel saat restart (pencegahan produksi)
    try:
        import sqlite3
        con = sqlite3.connect("/data/panel.db")
        con.row_factory = sqlite3.Row
        for row in con.execute("SELECT * FROM users WHERE merchant_session IS NOT NULL AND merchant_session != ''"):
            try:
                rekonsiliasi_masa_aktif(dict(row))
            except Exception:
                pass
        con.close()
    except Exception:
        pass


def current_user(request: Request) -> sqlite3.Row | None:
    token = request.cookies.get("panel_token", "")
    if not token:
        return None
    with db() as c:
        return c.execute(
            "SELECT u.* FROM auth_tokens t JOIN users u ON u.id = t.user_id WHERE t.token = ?",
            (token,),
        ).fetchone()


def trial_active(user: sqlite3.Row) -> bool:
    try:
        return datetime.fromisoformat(user["trial_expires_at"]) > datetime.now(timezone.utc)
    except Exception:
        return False


def _free_tier_sisa(user: dict) -> tuple[int, bool]:
    """Free tier 30 balasan berlaku 3 hari sejak created_at. Setelah 3 hari → limit free = 0.

    Return (limit_free, habis). Free abadi (tanpa expired paket) tapi kuota cuma 3 hari,
    setelah itu user tetap free tier (akun tidak 'berakhir') namun harus topup PAYG @500
    karena kuota free sudah 0.
    """
    try:
        u = dict(user)
        created = _dt(u.get("created_at"))
        if not created:
            return TRIAL_KUOTA, False
        batas = created + timedelta(days=FREE_TIER_HARI)
        habis = datetime.now(timezone.utc) >= batas
        return (0 if habis else TRIAL_KUOTA), habis
    except Exception:
        return TRIAL_KUOTA, False


def _free_tier_aktif(user: dict) -> bool:
    limit, _ = _free_tier_sisa(user)
    return limit > 0


def _belum(v) -> bool:
    if not v:
        return False
    try:
        return datetime.fromisoformat(v) > datetime.now(timezone.utc)
    except Exception:
        return False


def akun_aktif(user) -> bool:
    """Aktif bila: paket berbayar masih berlaku, ATAU masih dalam free 3-hari, ATAU (free abadi tanpa kuota).
    Free tier tidak pernah expired — akun selalu aktif, hanya kuotanya yang 0 setelah 3 hari."""
    if user["is_admin"]:
        return True
    if _belum(user["langganan_expires_at"]):
        return True
    # free tier abadi: akun tidak pernah 'berakhir' hanya karena paket expired / free habis
    # (kuota free 3 hari habis → tetap aktif, PAYG @500 berlaku; cek di free_tier_sisa/info_kuota)
    return True


def status_akun(user) -> str:
    if user["is_admin"]:
        return "aktif"
    if _belum(user["langganan_expires_at"]):
        return "aktif"
    # paket expired → free tier (abadi), bukan 'berakhir'
    return "aktif"


def require_admin(request: Request):
    user = current_user(request)
    if not user:
        return None, RedirectResponse("/login", status_code=303)
    if not user["is_admin"]:
        halaman = """<!DOCTYPE html><html lang="id"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Tidak punya akses</title></head>
<body style="font-family: system-ui, sans-serif; background:#F8FAFC; color:#0F172A; padding:48px 22px;">
<main style="max-width:520px; margin:0 auto;">
<h1 style="font-size:1.6rem;">Anda tidak punya akses ke halaman ini.</h1>
<p style="margin-top:12px; color:#475569;">Halaman ini hanya untuk admin CSku.</p>
<p style="margin-top:22px;"><a href="/dashboard" style="color:#047857;">Kembali ke dashboard</a></p>
</main></body></html>"""
        return None, HTMLResponse(halaman, status_code=403)
    return user, None


# -- Alamat & Kurir + RajaOngkir proxy ----------------------------------------

def _parse_kurir_pilihan(raw):
    import json as _j
    try:
        s = (raw or "").strip()
        if s.startswith("["):
            arr = _j.loads(s)
            codes = [str(x).strip().lower() for x in (arr or [])]
        elif s:
            codes = [x.strip().lower() for x in s.split(",")]
        else:
            codes = []
    except Exception:
        codes = []
    out = []
    seen = set()
    for c in codes:
        if c in RAJAONGKIR_COURIERS and c not in seen:
            out.append(c)
            seen.add(c)
    return out

def _kurir_pilihan_untuk_api(raw):
    codes = _parse_kurir_pilihan(raw)
    if not codes:
        return "jne:jnt:sicepat"
    return ":".join(codes)

@app.get("/api/rajaongkir/couriers")
def api_rajaongkir_couriers(request: Request):
    user, red = login_required(request)
    if red:
        return JSONResponse({"ok": False, "error": "Belum login."}, 401)
    data = [{"code": c, "label": COURIER_LABELS.get(c, c.upper())} for c in RAJAONGKIR_COURIERS]
    return JSONResponse({"ok": True, "data": data})

@app.get("/api/rajaongkir/search")
def api_rajaongkir_search(request: Request, q: str = "", limit: int = 10):
    user, red = login_required(request)
    if red:
        return JSONResponse({"ok": False, "error": "Belum login."}, 401)
    q = (q or "").strip()
    if len(q) < 2:
        return JSONResponse({"ok": False, "error": "Kata kunci minimal 2 huruf."}, 400)
    if not RAJAONGKIR_API_KEY:
        return JSONResponse({"ok": False, "error": "Layanan alamat belum dikonfigurasi."}, 503)
    limit = max(1, min(20, int(limit or 10)))
    try:
        import httpx as _hx
        with _hx.Client(timeout=12) as cli:
            r = cli.get(RAJAONGKIR_BASE_URL + "/destination/domestic-destination", headers={"key": RAJAONGKIR_API_KEY}, params={"search": q, "limit": limit})
            j = r.json()
            if r.status_code != 200 or j.get("meta", {}).get("status") != "success":
                return JSONResponse({"ok": False, "error": j.get("meta", {}).get("message") or "Gagal mencari alamat.", "raw": j}, r.status_code if r.status_code >= 400 else 400)
            out = []
            for d in (j.get("data") or []):
                out.append({"id": str(d.get("id")), "label": d.get("label") or "", "province": d.get("province_name") or "", "city": d.get("city_name") or "", "district": d.get("district_name") or "", "subdistrict": d.get("subdistrict_name") or "", "zip_code": d.get("zip_code") or ""})
            return JSONResponse({"ok": True, "data": out})
    except Exception:
        return JSONResponse({"ok": False, "error": "Gagal terhubung ke layanan alamat."}, 502)

@app.post("/api/rajaongkir/cek-ongkir")
async def api_rajaongkir_cek_ongkir(request: Request):
    user, red = login_required(request)
    if red:
        return JSONResponse({"ok": False, "error": "Belum login."}, 401)
    if not RAJAONGKIR_API_KEY:
        return JSONResponse({"ok": False, "error": "Layanan ongkir belum dikonfigurasi."}, 503)
    try:
        body = await request.json()
    except Exception:
        body = {}
    origin = str(body.get("origin") or body.get("origin_id") or "").strip()
    destination = str(body.get("destination") or body.get("destination_id") or "").strip()
    weight = int(body.get("weight") or 1000)
    courier = (body.get("courier") or "").strip().lower()
    if not courier:
        sesi = (user["nomor_bot"] or user["merchant_session"] or "").strip()
        try:
            row = read_merchant(sesi) if sesi else None
            courier = _kurir_pilihan_untuk_api((row or {}).get("kurir_pilihan") or "")
        except Exception:
            courier = "jne:jnt:sicepat"
    parts = [c.strip() for c in courier.split(":") if c.strip()]
    parts = [c for c in parts if c in RAJAONGKIR_COURIERS]
    if not parts:
        return JSONResponse({"ok": False, "error": "Kurir tidak valid."}, 400)
    courier = ":".join(parts)
    if not origin or not destination:
        return JSONResponse({"ok": False, "error": "origin dan destination wajib diisi."}, 400)
    weight = max(1, min(50000, weight))
    try:
        import httpx as _hx
        with _hx.Client(timeout=15) as cli:
            r = cli.post(RAJAONGKIR_BASE_URL + "/calculate/domestic-cost", headers={"key": RAJAONGKIR_API_KEY}, data={"origin": origin, "destination": destination, "weight": str(weight), "courier": courier, "price": "lowest"})
            j = r.json()
            if r.status_code != 200 or j.get("meta", {}).get("status") != "success":
                return JSONResponse({"ok": False, "error": j.get("meta", {}).get("message") or "Gagal menghitung ongkir.", "raw": j}, r.status_code if r.status_code >= 400 else 400)
            return JSONResponse({"ok": True, "data": j.get("data") or []})
    except Exception:
        return JSONResponse({"ok": False, "error": "Gagal terhubung ke layanan ongkir."}, 502)

@app.get("/api/merchant/alamat")
def api_merchant_alamat_get(request: Request):
    user, red = login_required(request)
    if red:
        return JSONResponse({"ok": False, "error": "Belum login."}, 401)
    sesi = (user["nomor_bot"] or user["merchant_session"] or "").strip()
    if not sesi:
        return JSONResponse({"ok": True, "data": {}})
    row = read_merchant(sesi) or {}
    return JSONResponse({"ok": True, "data": {"alamat_jalan": row.get("alamat_jalan") or "", "alamat_kelurahan": row.get("alamat_kelurahan") or "", "alamat_kecamatan": row.get("alamat_kecamatan") or "", "alamat_kota": row.get("alamat_kota") or "", "alamat_provinsi": row.get("alamat_provinsi") or "", "alamat_kodepos": row.get("alamat_kodepos") or "", "alamat_catatan": row.get("alamat_catatan") or "", "rajaongkir_origin_id": row.get("rajaongkir_origin_id") or "", "rajaongkir_origin_label": row.get("rajaongkir_origin_label") or "", "kurir_pilihan": _parse_kurir_pilihan(row.get("kurir_pilihan") or ""), "couriers": [{"code": c, "label": COURIER_LABELS.get(c, c.upper())} for c in RAJAONGKIR_COURIERS]}})

@app.put("/api/merchant/alamat")
async def api_merchant_alamat_put(request: Request):
    user, red = login_required(request)
    if red:
        return JSONResponse({"ok": False, "error": "Belum login."}, 401)
    sesi = (user["nomor_bot"] or user["merchant_session"] or "").strip()
    if not sesi:
        return JSONResponse({"ok": False, "error": "Nomor bot belum tersimpan. Simpan data merchant dulu."}, 400)
    try:
        body = await request.json()
    except Exception:
        body = {}
    _ensure_alamat_schema()
    alamat_jalan = (body.get("alamat_jalan") or "").strip()[:500]
    alamat_kelurahan = (body.get("alamat_kelurahan") or "").strip()[:100]
    alamat_kecamatan = (body.get("alamat_kecamatan") or "").strip()[:100]
    alamat_kota = (body.get("alamat_kota") or "").strip()[:100]
    alamat_provinsi = (body.get("alamat_provinsi") or "").strip()[:100]
    alamat_kodepos = re.sub(r"[^0-9]", "", body.get("alamat_kodepos") or "")[:10]
    alamat_catatan = (body.get("alamat_catatan") or "").strip()[:500]
    ori_id = (body.get("rajaongkir_origin_id") or "").strip()[:20]
    ori_label = (body.get("rajaongkir_origin_label") or "").strip()[:500]
    raw_kurir = body.get("kurir_pilihan")
    if isinstance(raw_kurir, list):
        kurir_codes = [str(x).strip().lower() for x in raw_kurir]
    elif isinstance(raw_kurir, str):
        kurir_codes = [x.strip().lower() for x in raw_kurir.split(",") if x.strip()]
    else:
        kurir_codes = []
    kurir_codes = [c for c in kurir_codes if c in RAJAONGKIR_COURIERS]
    seen=set()
    uniq=[]
    for c in kurir_codes:
        if c not in seen:
            uniq.append(c); seen.add(c)
    import json as _j
    kurir_json = _j.dumps(uniq, ensure_ascii=False)
    if alamat_kodepos and not re.fullmatch(r"\d{4,10}", alamat_kodepos):
        return JSONResponse({"ok": False, "error": "Kode pos tidak valid."}, 400)
    try:
        with pg_conn() as conn:
            conn.execute("UPDATE wa_merchant SET alamat_jalan=%s, alamat_kelurahan=%s, alamat_kecamatan=%s, alamat_kota=%s, alamat_provinsi=%s, alamat_kodepos=%s, alamat_catatan=%s, rajaongkir_origin_id=%s, rajaongkir_origin_label=%s, kurir_pilihan=%s WHERE session=%s", (alamat_jalan, alamat_kelurahan, alamat_kecamatan, alamat_kota, alamat_provinsi, alamat_kodepos, alamat_catatan, ori_id, ori_label, kurir_json, sesi))
    except Exception:
        return JSONResponse({"ok": False, "error": "Gagal menyimpan alamat."}, 500)
    audit(user["username"], "merchant.alamat", f"user:{user['id']}", {"session": sesi, "origin_id": ori_id})
    return JSONResponse({"ok": True, "message": "Alamat tersimpan."})



# ---------------------------------------------------------------- API kasir (JSON, dipakai dashboard + n8n)
@app.get("/api/merchant/cashier-settings")
def api_cashier_settings_get(request: Request):
    user, red = login_required(request)
    if red:
        return JSONResponse({"ok": False, "error": "Belum login."}, 401)
    sesi = (user["nomor_bot"] or user["merchant_session"] or "").strip()
    if not sesi:
        return JSONResponse({"ok": True, "data": {"rekening_bank":"", "rekening_norek":"", "rekening_an":"", "admin_chat_id":""}})
    m = read_merchant(sesi) or {}
    return JSONResponse({"ok": True, "data": {
        "rekening_bank": m.get("rekening_bank","") or "",
        "rekening_norek": m.get("rekening_norek","") or "",
        "rekening_an": m.get("rekening_an","") or "",
        "admin_chat_id": m.get("admin_chat_id","") or m.get("admin_wa","") or "",
    }})

@app.put("/api/merchant/cashier-settings")
async def api_cashier_settings_put(request: Request):
    user, red = login_required(request)
    if red:
        return JSONResponse({"ok": False, "error": "Belum login."}, 401)
    sesi = (user["nomor_bot"] or user["merchant_session"] or "").strip()
    if not sesi:
        return JSONResponse({"ok": False, "error": "Nomor bot belum tersimpan. Simpan data merchant dulu."}, 400)
    try:
        body = await request.json()
    except Exception:
        body = {}
    bank = (body.get("rekening_bank") or "").strip()[:60]
    norek = re.sub(r"[^0-9]", "", body.get("rekening_norek") or "")[:30]
    an = (body.get("rekening_an") or "").strip()[:80]
    admin_chat = re.sub(r"\D", "", body.get("admin_chat_id") or "").strip()[:20]
    # admin_chat simpan sebagai angka saja (tanpa @), n8n/wa bisa tambah suffix
    if admin_chat and len(admin_chat) < 10:
        return JSONResponse({"ok": False, "error": "Nomor admin WA tidak valid."}, 400)
    try:
        with pg_conn() as conn:
            conn.execute(
                "UPDATE wa_merchant SET rekening_bank=%s, rekening_norek=%s, rekening_an=%s, admin_chat_id=%s WHERE session=%s",
                (bank, norek, an, admin_chat, sesi),
            )
    except Exception as e:
        return JSONResponse({"ok": False, "error": "Gagal menyimpan pengaturan kasir."}, 500)
    audit(user["username"], "merchant.cashier_settings", f"user:{user['id']}", {"session": sesi})
    return JSONResponse({"ok": True, "message": "Pengaturan kasir tersimpan."})

@app.get("/api/orders")
def api_orders_list(request: Request, status: str = "", limit: int = 100):
    user, red = login_required(request)
    if red:
        return JSONResponse({"ok": False, "error": "Belum login."}, 401)
    sesi = (user["nomor_bot"] or user["merchant_session"] or "").strip()
    if not sesi:
        return JSONResponse({"ok": True, "data": []})
    limit = max(1, min(200, int(limit or 100)))
    data = _wa_order_list(sesi, status or None, limit)
    return JSONResponse({"ok": True, "data": data})

@app.post("/api/orders/{order_id}/konfirmasi")
def api_order_konfirmasi(request: Request, order_id: str):
    user, red = login_required(request)
    if red:
        return JSONResponse({"ok": False, "error": "Belum login."}, 401)
    sesi = (user["nomor_bot"] or user["merchant_session"] or "").strip()
    ok, msg = _wa_order_update_status(order_id, sesi, "lunas")
    if not ok:
        return JSONResponse({"ok": False, "error": msg or "Gagal konfirmasi."}, 400)
    audit(user["username"], "order.konfirmasi", f"order:{order_id}", {"session": sesi})
    return JSONResponse({"ok": True, "message": "Pesanan dikonfirmasi lunas."})

@app.post("/api/orders/{order_id}/tolak")
def api_order_tolak(request: Request, order_id: str):
    user, red = login_required(request)
    if red:
        return JSONResponse({"ok": False, "error": "Belum login."}, 401)
    sesi = (user["nomor_bot"] or user["merchant_session"] or "").strip()
    ok, msg = _wa_order_update_status(order_id, sesi, "tolak")
    if not ok:
        return JSONResponse({"ok": False, "error": msg or "Gagal menolak."}, 400)
    audit(user["username"], "order.tolak", f"order:{order_id}", {"session": sesi})
    return JSONResponse({"ok": True, "message": "Pesanan ditolak."})


def login_required(request: Request):
    user = current_user(request)
    if not user:
        return None, RedirectResponse("/login", status_code=303)
    return user, None


def pg_conn():
    """Koneksi ke Postgres merchant. PG_DSN opsional; tanpa itu memakai variabel
    libpq standar (PGHOST/PGPORT/PGUSER/PGPASSWORD/PGDATABASE) dari environment."""
    if PG_DSN:
        return psycopg.connect(PG_DSN, connect_timeout=8)
    return psycopg.connect(connect_timeout=8)


# ---------------------------------------------------------------- postgres (wa_merchant)
def upsert_merchant(session: str, nama: str, admin: str, sheet: str, nama_bot: str = "", prompt_custom: str = "", user_id: int | None = None) -> dict:
    _ensure_alamat_schema()
    with pg_conn() as conn:
        # jaga-jaga kontainer lama / DB yang belum dimigrasi
        try:
            conn.execute("ALTER TABLE wa_merchant ADD COLUMN IF NOT EXISTS prompt_custom TEXT DEFAULT ''")
            conn.execute("ALTER TABLE wa_merchant ADD COLUMN IF NOT EXISTS user_id INTEGER")
        except Exception:
            pass
        if user_id is not None:
            row = conn.execute(
                """INSERT INTO wa_merchant
                       (session, nama_toko, admin_wa, spreadsheet_id, tab_produk, jam_operasional, aktif, nama_bot, prompt_custom, user_id)
                   VALUES (%s, %s, %s, %s, 'Produk', '09.00-21.00', TRUE, %s, %s, %s)
                   ON CONFLICT (session) DO UPDATE SET
                       nama_toko = EXCLUDED.nama_toko,
                       admin_wa = EXCLUDED.admin_wa,
                       spreadsheet_id = EXCLUDED.spreadsheet_id,
                       nama_bot = EXCLUDED.nama_bot,
                       prompt_custom = EXCLUDED.prompt_custom,
                       user_id = COALESCE(EXCLUDED.user_id, wa_merchant.user_id),
                       aktif = TRUE
                   RETURNING session, nama_toko, admin_wa, spreadsheet_id, aktif, nama_bot""",
                (session, nama, admin, sheet, nama_bot, prompt_custom, int(user_id)),
            ).fetchone()
        else:
            row = conn.execute(
                """INSERT INTO wa_merchant
                       (session, nama_toko, admin_wa, spreadsheet_id, tab_produk, jam_operasional, aktif, nama_bot, prompt_custom)
                   VALUES (%s, %s, %s, %s, 'Produk', '09.00-21.00', TRUE, %s, %s)
                   ON CONFLICT (session) DO UPDATE SET
                       nama_toko = EXCLUDED.nama_toko,
                       admin_wa = EXCLUDED.admin_wa,
                       spreadsheet_id = EXCLUDED.spreadsheet_id,
                       nama_bot = EXCLUDED.nama_bot,
                       prompt_custom = EXCLUDED.prompt_custom,
                       aktif = TRUE
                   RETURNING session, nama_toko, admin_wa, spreadsheet_id, aktif, nama_bot""",
                (session, nama, admin, sheet, nama_bot, prompt_custom),
            ).fetchone()
        return dict(zip(["session", "nama_toko", "admin_wa", "spreadsheet_id", "aktif", "nama_bot"], row))


def read_merchant(session: str) -> dict | None:
    _ensure_alamat_schema()
    with pg_conn() as conn:
        row = conn.execute(
            "SELECT session, nama_toko, admin_wa, spreadsheet_id, aktif, nama_bot,"
            " COALESCE(admin_chat_id,'') as admin_chat_id, COALESCE(rekening_bank,'') as rekening_bank,"
            " COALESCE(rekening_norek,'') as rekening_norek, COALESCE(rekening_an,'') as rekening_an,"
            " COALESCE(prompt_custom,'') as prompt_custom,"
            " COALESCE(alamat_jalan,'' ) as alamat_jalan, COALESCE(alamat_kelurahan,'' ) as alamat_kelurahan,"
            " COALESCE(alamat_kecamatan,'' ) as alamat_kecamatan, COALESCE(alamat_kota,'' ) as alamat_kota,"
            " COALESCE(alamat_provinsi,'' ) as alamat_provinsi, COALESCE(alamat_kodepos,'' ) as alamat_kodepos,"
            " COALESCE(alamat_catatan,'' ) as alamat_catatan,"
            " COALESCE(rajaongkir_origin_id,'' ) as rajaongkir_origin_id, COALESCE(rajaongkir_origin_label,'' ) as rajaongkir_origin_label,"
            " COALESCE(kurir_pilihan,'' ) as kurir_pilihan"
            " FROM wa_merchant WHERE session = %s",
            (session,),
        ).fetchone()
    if not row:
        return None
    keys = ["session", "nama_toko", "admin_wa", "spreadsheet_id", "aktif", "nama_bot",
            "admin_chat_id", "rekening_bank", "rekening_norek", "rekening_an", "prompt_custom",
            "alamat_jalan", "alamat_kelurahan", "alamat_kecamatan", "alamat_kota", "alamat_provinsi", "alamat_kodepos", "alamat_catatan",
            "rajaongkir_origin_id", "rajaongkir_origin_label", "kurir_pilihan"]
    return dict(zip(keys, row))


def nomor_pernah_trial(admin: str, bot: str, kecualikan_user_id: int = 0) -> str:
    """Nomor admin/bot sudah dipakai akun lain (trial/langganan apa pun)? Kembalikan alasan, kosong bila aman.

    Kunci dua nomor (admin & bot) secara silang: jika salah satu dari nomor yang dimasukkan
    pernah muncul sebagai admin_wa ATAU session di wa_merchant milik user lain, maka ditolak
    permanen (tidak peduli expired/free habis — 1x trial selamanya).
    Juga cek users.nomor_admin/nomor_bot (sumber kedua) agar nuyul tidak lolos via row lama.
    Dipakai saat onboarding POST /merchant — mengunci sejak awal, bukan saat expired.
    """
    if not admin and not bot:
        return ""
    # 1) wa_merchant (sumber utama, semua merchant yang pernah simpan — permanen, bukan filter berlaku_sampai)
    try:
        with pg_conn() as conn:
            row = conn.execute(
                "SELECT session, admin_wa FROM wa_merchant"
                " WHERE (admin_wa = %s OR admin_wa = %s OR session = %s OR session = %s)"
                " AND (user_id IS NULL OR user_id <> %s) LIMIT 1",
                (admin, bot, admin, bot, kecualikan_user_id or 0),
            ).fetchone()
            if row:
                sesi, adm = row[0], row[1]
                if bot and (bot == sesi or bot == adm):
                    return "Nomor bot ini sudah pernah dipakai uji coba. Satu nomor hanya untuk satu kali uji coba. Silakan pakai nomor lain atau lanjut berlangganan."
                return "Nomor admin ini sudah pernah dipakai uji coba. Satu nomor hanya untuk satu kali uji coba. Silakan pakai nomor lain atau lanjut berlangganan."
    except Exception:
        pass
    # 2) users.nomor_admin/nomor_bot (sumber kedua: akun lama yang belum migrasi wa_merchant) — cek permanen
    try:
        import sqlite3 as _sql
        con = _sql.connect(DB_PATH)
        con.row_factory = _sql.Row
        params = []
        where = []
        if admin:
            where.append("(nomor_admin = ? OR nomor_bot = ?)")
            params.extend([admin, admin])
        if bot:
            where.append("(nomor_admin = ? OR nomor_bot = ?)")
            params.extend([bot, bot])
        if where:
            q = "SELECT nomor_admin, nomor_bot FROM users WHERE (" + " OR ".join(where) + ") AND id <> ? LIMIT 1"
            params.append(int(kecualikan_user_id or 0))
            row2 = con.execute(q, params).fetchone()
            con.close()
            if row2:
                na, nb = (row2["nomor_admin"] or ""), (row2["nomor_bot"] or "")
                if bot and bot in (na, nb):
                    return "Nomor bot ini sudah pernah dipakai uji coba. Satu nomor hanya untuk satu kali uji coba. Silakan pakai nomor lain atau lanjut berlangganan."
                return "Nomor admin ini sudah pernah dipakai uji coba. Satu nomor hanya untuk satu kali uji coba. Silakan pakai nomor lain atau lanjut berlangganan."
        else:
            con.close()
    except Exception:
        try:
            con.close()
        except:
            pass
    return ""


# ---------------------------------------------------------------- mpwa
def mpwa_api(params: dict) -> dict:
    """Panggil API MPWA (api_key selalu ikut). Kembalikan dict JSON."""
    try:
        with httpx.Client(base_url=MPWA_BASE, timeout=25) as c:
            r = c.post("/api/send-message", data={"api_key": MPWA_API_KEY, **params})
            try:
                return {"http": r.status_code, "body": r.json()}
            except Exception:
                return {"http": r.status_code, "body": {"text": r.text[:200]}}
    except Exception as e:
        return {"http": 0, "body": {}, "error": str(e)[:120]}


def _mpwa_mysql():
    """Koneksi ke database MPWA (MySQL). Kredensial dari env MPWA_MYSQL_*."""
    import pymysql
    return pymysql.connect(
        host=os.environ.get("MPWA_MYSQL_HOST", "mpwa-db"),
        port=int(os.environ.get("MPWA_MYSQL_PORT", "3306")),
        user=os.environ.get("MPWA_MYSQL_USER", "mpwa"),
        password=os.environ.get("MPWA_MYSQL_PASS", ""),
        database=os.environ.get("MPWA_MYSQL_NAME", "mpwa"),
        connect_timeout=8,
    )


def mpwa_status(session: str) -> dict:
    """Status device MPWA: Connected / QR perlu dipindai / belum dibuat."""
    try:
        kon = _mpwa_mysql()
        try:
            with kon.cursor() as cur:
                cur.execute("SELECT status FROM devices WHERE body = %s LIMIT 1", (session,))
                row = cur.fetchone()
        finally:
            kon.close()
        if not row:
            return {"exists": False, "status": "BELUM_DIBUAT"}
        return {"exists": True, "status": "WORKING" if row[0] == "Connected" else "SCAN_QR"}
    except Exception as e:
        return {"exists": False, "status": "ERROR", "error": str(e)[:120]}


def mpwa_qr(session: str) -> dict:
    """Minta QR MPWA via node backend langsung (tanpa lewat PHP yang rusak).

    Alur: POST /backend-generate-qr {token} ke mpwa-node:3100.
    Jawab: {status:'qrcode', qrcode:'data:image/png;base64,...'} atau
    {status:True, message:'Connected'} bila sudah tersambung.
    """
    try:
        node_url = "http://mpwa-node:3100"
        with httpx.Client(base_url=node_url, timeout=40) as c:
            r = c.post("/backend-generate-qr", json={"token": session})
            try:
                body = r.json()
            except Exception:
                body = {"text": r.text[:200]}
            return {"http": r.status_code, "body": body if isinstance(body, dict) else {}}
    except Exception as e:
        return {"http": 0, "body": {}, "error": str(e)[:120]}


def mpwa_pairing(session: str) -> dict:
    """Minta pairing code MPWA via Socket.IO (ConnectViaCode -> event 'code').

    Token device = nomor bot (getSavedPhoneNumber pakai token langsung).
    Kembalikan {'ok', 'code'} — code 8 digit tanpa strip.
    """
    try:
        from socketio import SimpleClient as _SC  # type: ignore
        sio_exc = None
    except Exception as e:
        sio_exc = e
        _SC = None
    if _SC is None:
        return {"ok": False, "error": f"socketio belum terpasang: {sio_exc}"[:120]}
    try:
        sio = _SC()
        sio.connect("http://mpwa-node:3100", transports=["websocket", "polling"])
        sio.emit("ConnectViaCode", session)
        code = ""
        import time as _t
        akhir = _t.time() + 45
        while _t.time() < akhir:
            try:
                ev, data = sio.receive(timeout=5)
            except Exception:
                continue
            if ev == "code" and isinstance(data, dict) and data.get("token") == session:
                code = str(data.get("data", "")).replace("-", "")
                break
            if ev == "connection-open" and isinstance(data, dict) and data.get("token") == session:
                break
        try:
            sio.disconnect()
        except Exception:
            pass
        if code:
            return {"ok": True, "code": code}
        return {"ok": False, "error": "Kode tidak keluar dalam 45 detik. Coba lagi."}
    except Exception as e:
        return {"ok": False, "error": str(e)[:120]}


def mpwa_webhook(session: str, url: str) -> dict:
    """Set webhook device MPWA ke webhook n8n MPWA (langsung ke database MPWA)."""
    try:
        kon = _mpwa_mysql()
        try:
            with kon.cursor() as cur:
                n = cur.execute("UPDATE devices SET webhook = %s WHERE body = %s", (url, session))
                if n == 0:
                    cur.execute(
                        "INSERT INTO devices (body, webhook, user_id, status, created_at, updated_at) "
                        "VALUES (%s, %s, (SELECT id FROM users ORDER BY id LIMIT 1), 'Disconnect', NOW(), NOW())",
                        (session, url),
                    )
            kon.commit()
        finally:
            kon.close()
        return {"http": 200, "ok": True, "device": session}
    except Exception as e:
        return {"http": 0, "ok": False, "error": str(e)[:120]}


# ---------------------------------------------------------------- waha
def waha_client() -> httpx.Client:
    return httpx.Client(base_url=WAHA_BASE, headers={"X-Api-Key": WAHA_KEY}, timeout=25)


def waha_sessions() -> list[dict]:
    try:
        with waha_client() as c:
            r = c.get("/api/sessions")
            return r.json() if r.status_code == 200 else []
    except Exception:
        return []

def wa_gateway_status(session: str) -> dict:
    """Status WA sesuai gateway aktif (mpwa atau waha).

    FIX akar 2026-10-09: admin_users + admin_user_detail + admin_user_json
    sebelumnya hardcode waha_status() padahal WA_GATEWAY=mpwa (WAHA sudah mati).
    Dashboard user sudah pakai gateway-aware sejak awal; sekarang admin juga.
    """
    if WA_GATEWAY == "mpwa":
        return mpwa_status(session)
    return waha_status(session)


def waha_status(session: str) -> dict:
    try:
        with waha_client() as c:
            r = c.get(f"/api/sessions/{session}")
            if r.status_code == 200:
                return {"exists": True, "status": r.json().get("status", "UNKNOWN")}
        for s in waha_sessions():
            if s.get("name") == session:
                return {"exists": True, "status": s.get("status", "UNKNOWN")}
        return {"exists": False, "status": "BELUM_DIBUAT"}
    except Exception as e:
        return {"exists": False, "status": "ERROR", "error": str(e)[:120]}


def waha_start(session: str) -> dict:
    """Buat + mulai session WAHA. Aman dipanggil berulang."""
    with waha_client() as c:
        c.post("/api/sessions", json={"name": session, "config": {"now": False}})
        wh = waha_webhook(session)
        r = c.post("/api/sessions/start", json={"name": session})
        out = {"http": r.status_code, "body": (r.json() if r.headers.get("content-type", "").startswith("application/json") else {"text": r.text[:200]})}
        out["webhook"] = wh
        return out


def _n8n_webhook_default() -> str:
    """URL webhook n8n yang bisa dijangkau container WAHA.

    Validator WAHA menolak hostname docker internal sehingga harus pakai IP.
    Panel juga terhubung ke network waha_default, jadi panel memindai kandidat
    IP n8n (hasil resolve DNS + subnet waha_default) dan memakai IP yang port
    5678-nya benar-benar merespons dengan identitas n8n. Env N8N_WEBHOOK_URL
    bila diisi manual selalu menang.
    """
    manual = os.environ.get("N8N_WEBHOOK_URL", "").strip()
    if manual:
        return manual.rstrip("/")
    kandidat = []
    # DAHULUKAN subnet waha_default: hanya IP di sini yang bisa dijangkau WAHA.
    # Hasil resolve DNS (172.18.x) sengaja ditaruh belakangan sebagai cadangan.
    try:
        sendiri = socket.gethostbyname(socket.gethostname())
        if sendiri.startswith("172.22."):
            dasar = ".".join(sendiri.split(".")[:3])
            for ekor in range(2, 30):
                kandidat.append(f"{dasar}.{ekor}")
    except Exception:
        pass
    fb = os.environ.get("N8N_WEBHOOK_URL_FALLBACK", "http://172.22.0.4:5678")
    try:
        kandidat.append(fb.rstrip("/").split("//")[-1].split(":")[0])
    except Exception:
        pass
    try:
        for fam, typ, proto, canon, addr in socket.getaddrinfo("n8n-server_n8n_1", 5678, socket.AF_INET):
            kandidat.append(addr[0])
    except Exception:
        pass
    import http.client as _hc
    for ip in dict.fromkeys(kandidat):
        try:
            kon = _hc.HTTPConnection(ip, 5678, timeout=1.5)
            kon.request("GET", "/")
            resp = kon.getresponse()
            badan = resp.read(200).decode("utf-8", "ignore")
            kon.close()
            if resp.status in (200, 404) and ("n8n" in badan.lower() or resp.status == 404):
                # 404 dari n8n = server n8n yang menjawab (path / tidak ada)
                return f"http://{ip}:5678/webhook/chat-umkm-waha"
        except Exception:
            continue
    return f"http://{kandidat[0]}:5678/webhook/chat-umkm-waha" if kandidat else "http://n8n-server_n8n_1:5678/webhook/chat-umkm-waha"


def waha_webhook(session: str) -> dict:
    """Daftarkan webhook n8n ke session WAHA agar pesan masuk diteruskan ke bot.

    Webhook disimpan di SessionConfig.webhooks (PUT /api/sessions/{name}),
    bukan endpoint terpisah. Dipanggil setiap sesi dibuat/dimulai ulang karena
    sesi baru tidak membawa konfigurasi webhook (tanpa ini pesan masuk tidak
    pernah sampai ke n8n). Update config tidak memutus koneksi WA.
    """
    url = _n8n_webhook_default()
    try:
        with waha_client() as c:
            payload = {"config": {"webhooks": [{"url": url, "events": ["message"]}]}}
            r = c.put(f"/api/sessions/{session}", json=payload)
            return {"http": r.status_code, "url": url, "ok": r.status_code in (200, 201)}
    except Exception as e:
        return {"http": 0, "url": url, "ok": False, "error": str(e)[:120]}



# ---------------------------------------------------------------- kasir MVP (wa_order + rekening)
def _cashier_status_values() -> set:
    return {"menunggu_transfer", "menunggu_cek", "lunas", "tolak"}

def _wa_order_list(session: str, status: str | None = None, limit: int = 100) -> list:
    q = "SELECT id::text as id, session, chat_id, customer_name, alamat, hp, items, total, bukti_url, status, created_at, updated_at FROM wa_order WHERE session = %s"
    params: list = [session]
    if status and status in _cashier_status_values():
        q += " AND status = %s"
        params.append(status)
    q += " ORDER BY created_at DESC LIMIT %s"
    params.append(limit)
    try:
        with pg_conn() as conn:
            rows = conn.execute(q, tuple(params)).fetchall()
        cols = ["id","session","chat_id","customer_name","alamat","hp","items","total","bukti_url","status","created_at","updated_at"]
        out = []
        for r in rows:
            d = dict(zip(cols, r))
            for k in ("created_at","updated_at"):
                v = d.get(k)
                if hasattr(v, "isoformat"):
                    try:
                        d[k] = v.isoformat()
                    except Exception:
                        d[k] = str(v)
            out.append(d)
        return out
    except Exception:
        return []

def _wa_order_update_status(order_id: str, session: str, new_status: str) -> tuple[bool, str]:
    if new_status not in _cashier_status_values():
        return False, "Status tidak dikenal."
    try:
        with pg_conn() as conn:
            row = conn.execute("SELECT session, status FROM wa_order WHERE id = %s::uuid", (order_id,)).fetchone()
            if not row:
                return False, "Pesanan tidak ditemukan."
            if row[0] != session:
                return False, "Pesanan bukan milik toko Anda."
            conn.execute("UPDATE wa_order SET status = %s, updated_at = now() WHERE id = %s::uuid", (new_status, order_id))
        return True, ""
    except Exception as e:
        return False, str(e)[:160]

# ---------------------------------------------------------------- halaman
@app.get("/", response_class=HTMLResponse)
def landing(request: Request):
    """Halaman depan publik. Harga diambil dari tabel paket (diatur admin)."""
    s = get_settings()
    paket_list = []
    for p in daftar_paket(aktif_only=True):
        d = dict(p)
        d["harga_tampil"] = rupiah(p["harga_bulan"])
        d["kuota_tampil"] = ribuan(p["limit_pesan_bulan"])
        paket_list.append(d)
    return templates.TemplateResponse(
        "landing.html",
        {
            "request": request,
            "user": current_user(request),
            "paket_list": paket_list,
            "masa_hari": s["masa_langganan_hari"],
        },
    )


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, error: str = ""):
    return templates.TemplateResponse("login.html", {"request": request, "error": error})


@app.post("/login")
def login_submit(request: Request, username: str = Form(...), password: str = Form(...)):
    with db() as c:
        user = c.execute("SELECT * FROM users WHERE username = ?", (username.strip().lower(),)).fetchone()
    if not user:
        return templates.TemplateResponse(request, "login.html", {"error": "Username tidak ditemukan."}, status_code=400)
    _, dk = hash_password(password, user["salt"])
    if not hmac_compare(dk, user["password_hash"]):
        return templates.TemplateResponse(request, "login.html", {"error": "Password salah."}, status_code=400)
    token = secrets.token_urlsafe(32)
    with db() as c:
        c.execute("INSERT INTO auth_tokens (token, user_id, created_at) VALUES (?, ?, ?)", (token, user["id"], now_iso()))
    resp = RedirectResponse("/dashboard", status_code=303)
    resp.set_cookie("panel_token", token, httponly=True, samesite="lax", max_age=60 * 60 * 24 * 14)
    return resp


@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request, error: str = ""):
    return templates.TemplateResponse("register.html", {"request": request, "error": error})


@app.post("/register")
def register_submit(request: Request, username: str = Form(...), password: str = Form(...)):
    username = username.strip().lower()
    errors = []
    if not re.fullmatch(r"[a-z0-9_.-]{3,32}", username):
        errors.append("Username 3-32 karakter (huruf kecil, angka, titik, garis).")
    if len(password) < 8:
        errors.append("Password minimal 8 karakter.")
    if errors:
        return templates.TemplateResponse(request, "register.html", {"error": " ".join(errors)}, status_code=400)
    salt, dk = hash_password(password)
    exp = (datetime.now(timezone.utc) + timedelta(hours=TRIAL_HOURS)).isoformat()
    try:
        with db() as c:
            cur = c.execute(
                "INSERT INTO users (username, password_hash, salt, created_at, trial_expires_at) VALUES (?, ?, ?, ?, ?)",
                (username, dk, salt, now_iso(), exp),
            )
            uid = cur.lastrowid
            token = secrets.token_urlsafe(32)
            c.execute("INSERT INTO auth_tokens (token, user_id, created_at) VALUES (?, ?, ?)", (token, uid, now_iso()))
            paket_awal = c.execute("SELECT id FROM paket WHERE kode = 'kios'").fetchone()
            c.execute(
                "INSERT INTO langganan (user_id, paket_id, status, sumber, mulai_at, berakhir_at,"
                " nominal, mata_uang, catatan, dibuat_at, diperbarui_at)"
                " VALUES (?, ?, 'trial', 'trial', ?, ?, 0, 'IDR', 'uji coba 1 hari', ?, ?)",
                (uid, paket_awal["id"] if paket_awal else None, now_iso(), exp, now_iso(), now_iso()),
            )
    except sqlite3.IntegrityError:
        return templates.TemplateResponse(request, "register.html", {"error": "Username sudah dipakai. Silakan pakai username lain."}, status_code=400)
    audit("system", "user.daftar", f"user:{uid}", {"username": username})
    resp = RedirectResponse("/mulai", status_code=303)
    resp.set_cookie("panel_token", token, httponly=True, samesite="lax", max_age=60 * 60 * 24 * 14)
    return resp


@app.post("/logout")
def logout(request: Request):
    token = request.cookies.get("panel_token", "")
    with db() as c:
        c.execute("DELETE FROM auth_tokens WHERE token = ?", (token,))
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie("panel_token")
    return resp


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: Request, info: str = "", error: str = ""):
    user, red = login_required(request)
    if red:
        return red
    user = dict(user)
    saved = read_merchant(user.get("nomor_bot") or user.get("merchant_session")) if (user.get("nomor_bot") or user.get("merchant_session")) else None
    sesi = user.get("nomor_bot") or user.get("merchant_session") or ""
    wa = (mpwa_status(sesi) if WA_GATEWAY == "mpwa" else waha_status(sesi)) if sesi else {"exists": False, "status": "BELUM_DIBUAT", "gateway": WA_GATEWAY}
    kuota = info_kuota(user)
    ms_aktif = user.get("langganan_expires_at") or user.get("trial_expires_at")
    langkah = int(user.get("onboarding_step") or 0)
    return templates.TemplateResponse(
        "dashboard.html",
        {
            "request": request,
            "user": user,
            "saved": saved or {},
            "wa": wa,
            "trial_active": akun_aktif(user),
            "trial_expires": user["langganan_expires_at"] or user["trial_expires_at"],
            "masa_wib": waktu_wib(ms_aktif),
            "masa_tanggal": tanggal_wib(ms_aktif),
            "akun_status": status_akun(user),
            "kuota": kuota,
            "langkah": langkah,
            "data_lengkap": langkah >= 4 and bool(saved),
            "error": error,
            "info": info,
            # PAYG untuk kartu dashboard (jangan blank: Rp0 dsb)
            "payg_saldo": kuota.get("payg_saldo") or 0,
            "payg_saldo_tampil": kuota.get("payg_saldo_tampil") or "Rp0",
            "payg_tarif": kuota.get("tarif_payg") or 500,
            "payg_estimasi": kuota.get("estimasi_payg") or 0,
            "payg_paket_label": ("Masa uji coba" if (kuota.get("status_langganan") == "trial")
                                 else "Paket " + (kuota.get("paket_nama") or "Free")),
        },
    )


@app.post("/merchant")
def save_merchant(
    request: Request,
    nama_merchant: str = Form(...),
    nomor_admin: str = Form(...),
    nomor_bot: str = Form(...),
    link_spreadsheet: str = Form(...),
    nama_bot: str = Form(""),
    prompt_custom: str = Form(""),
):
    user, red = login_required(request)
    if red:
        return red
    if not akun_aktif(user):  # free abadi: akun tidak pernah berakhir, hanya kuota 0 + PAYG
        pass

    nama = nama_merchant.strip()
    admin = norm_phone(nomor_admin)
    bot = norm_phone(nomor_bot)
    sheet = sheet_id(link_spreadsheet)
    nm_bot = (nama_bot or "").strip()[:40]
    prompt_custom = (prompt_custom or "").strip()[:2000]

    errors = []
    if len(nama) < 2:
        errors.append("Nama merchant wajib diisi.")
    if len(nm_bot) < 2:
        errors.append("Nama bot/CS wajib diisi (contoh: Mina).")
    if not admin:
        errors.append("Nomor admin tidak valid (contoh: 081234567890).")
    if not bot:
        errors.append("Nomor bot tidak valid (contoh: 081234567890).")
    if admin and bot and admin == bot:
        errors.append("Nomor bot tidak boleh sama dengan nomor admin.")
    if not errors:
        cegah = nomor_pernah_trial(admin, bot, user["id"])
        if cegah:
            errors.append(cegah)
    if not sheet:
        errors.append("Link spreadsheet tidak valid. Harus URL Google Sheets atau ID-nya.")
    if errors:
        return JSONResponse({"ok": False, "error": " ".join(errors)}, 400)

    try:
        row = upsert_merchant(bot, nama, admin, sheet, nm_bot, prompt_custom, user_id=user["id"])
    except Exception:
        return JSONResponse({"ok": False, "error": "Gagal menyimpan ke database merchant. Coba lagi."}, 500)

    with db() as c:
        # migrasinya sudah jalan, tapi jaga-jaga container lama: ADD COLUMN aman bila belum ada
        try:
            cols = [r[1] for r in c.execute("PRAGMA table_info(users)")]
            if "prompt_custom" not in cols:
                c.execute("ALTER TABLE users ADD COLUMN prompt_custom TEXT DEFAULT ''")
        except Exception:
            pass
        c.execute(
            "UPDATE users SET merchant_session = ?, nama_merchant = ?, nomor_admin = ?,"
            " nomor_bot = ?, link_spreadsheet = ?, prompt_custom = ?, onboarding_step = MAX(COALESCE(onboarding_step,0), 4) WHERE id = ?",
            (bot, nama, admin, bot, sheet, prompt_custom, user["id"]),
        )
    user = dict(user) | {"nomor_bot": bot, "merchant_session": bot}
    audit(user["username"], "merchant.simpan", f"user:{user['id']}", {"session": bot})
    sinkron_limit_merchant(dict(user) | {"nomor_bot": bot, "merchant_session": bot})

    return JSONResponse({"ok": True, "data": row, "message": "Data merchant tersimpan. Bot akan membaca produk dari spreadsheet itu."})


@app.post("/wa/start")
def wa_start(request: Request):
    user, red = login_required(request)
    if red:
        return red
    if not user["merchant_session"]:
        return JSONResponse({"ok": False, "error": "Simpan data merchant dulu (nomor bot) sebelum menyambungkan WhatsApp."}, 400)
    if WA_GATEWAY == "mpwa":
        out = mpwa_qr(user["merchant_session"])
        wh = mpwa_webhook(user["merchant_session"], _n8n_mpwa_webhook_default())
        body = out.get("body", {})
        qr = body.get("qrcode")
        if body.get("status") is True or body.get("message") == "Connected":
            return JSONResponse({"ok": True, "http": out.get("http"), "body": {"status": "Connected"},
                                 "message": "Perangkat sudah tersambung."})
        return JSONResponse({"ok": out.get("http") == 200, "http": out.get("http"),
                             "body": {"status": body.get("status"), "qrcode": qr, "webhook": wh},
                             "message": "Scan QR di bawah dengan WhatsApp di ponsel."})
    out = waha_start(user["merchant_session"])
    return JSONResponse({"ok": out["http"] in (200, 201), "http": out["http"], "body": out["body"],
                         "message": "Sesi perangkat bot dibuat. Scan QR di bawah, atau pakai kode sambung."})


def _n8n_mpwa_webhook_default() -> str:
    # Saklar n8n <-> FastAPI: baca dari panel.db settings.engine_active
    # - n8n     -> N8N_URL/webhook/chat-mpwa-umkm (109 nodes, existing)
    # - fastapi -> engine_fastapi_url (umkm-engine :48331)
    try:
        with db() as _c:
            row = _c.execute("SELECT value FROM settings WHERE key='engine_active'").fetchone()
            active = (row["value"] if row else "n8n").strip().lower()
            if active == "fastapi":
                r2 = _c.execute("SELECT value FROM settings WHERE key='engine_fastapi_url'").fetchone()
                url2 = (r2["value"] if r2 else "").strip()
                if url2:
                    return url2.rstrip("/")
    except Exception:
        pass
    manual = os.environ.get("N8N_MPWA_WEBHOOK_URL", "").strip()
    if manual:
        return manual.rstrip("/")
    pub = os.environ.get("N8N_URL", "").strip().rstrip("/")
    if pub:
        return pub + "/webhook/chat-mpwa-umkm"
    return "http://n8n-server_n8n_1:5678/webhook/chat-mpwa-umkm"


def _engine_webhook_url() -> str:
    """URL webhook sesuai engine aktif."""
    return _n8n_mpwa_webhook_default()


def _switch_all_mpwa_webhooks(target: str) -> dict:
    """Pindahkan webhook MPWA semua merchant ke target. target: n8n|fastapi atau URL langsung."""
    if target.lower() in ("n8n", "fastapi"):
        # resolve via settings
        url = _n8n_mpwa_webhook_default() if False else ""  # placeholder
        # force read settings for target
        try:
            with db() as _c:
                _c.execute("UPDATE settings SET value=? WHERE key='engine_active'", (target.lower(),))
                if target.lower() == "fastapi":
                    r = _c.execute("SELECT value FROM settings WHERE key='engine_fastapi_url'").fetchone()
                    url = (r["value"] if r else "").strip()
                else:
                    manual = os.environ.get("N8N_MPWA_WEBHOOK_URL", "").strip()
                    if manual:
                        url = manual.rstrip("/")
                    else:
                        pub = os.environ.get("N8N_URL", "").strip().rstrip("/")
                        url = (pub + "/webhook/chat-mpwa-umkm") if pub else "http://n8n-server_n8n_1:5678/webhook/chat-mpwa-umkm"
        except Exception as e:
            return {"ok": False, "error": str(e)}
    else:
        url = target.strip().rstrip("/")
    results = []
    try:
        with db() as _c:
            rows = list(_c.execute("SELECT merchant_session FROM users WHERE merchant_session IS NOT NULL AND merchant_session != ''"))
        sessions = [r[0] for r in rows]
        # also from wa_merchant
        try:
            import psycopg as _pg
            dsn = PG_DSN
            if dsn:
                _conn = _pg.connect(dsn, connect_timeout=8)
            else:
                _conn = _pg.connect(connect_timeout=8)
            with _conn as _cc:
                for r in _cc.execute("SELECT session FROM wa_merchant"):
                    s = r[0]
                    if s not in sessions:
                        sessions.append(s)
            _conn.close()
        except Exception:
            pass
        for sess in sessions:
            try:
                res = mpwa_webhook(sess, url)
                results.append({"session": sess, "ok": res.get("http") in (200, 201) if isinstance(res, dict) else True, "res": res})
            except Exception as e:
                results.append({"session": sess, "ok": False, "error": str(e)})
        return {"ok": True, "url": url, "sessions": results}
    except Exception as e:
        return {"ok": False, "error": str(e), "url": url}


@app.get("/wa/status")
def wa_status(request: Request):
    user, red = login_required(request)
    if red:
        return red
    if not user["merchant_session"]:
        return JSONResponse({"exists": False, "status": "BELUM_DIBUAT", "gateway": WA_GATEWAY})
    st = mpwa_status(user["merchant_session"]) if WA_GATEWAY == "mpwa" else waha_status(user["merchant_session"])
    st["gateway"] = WA_GATEWAY
    return JSONResponse(st)


@app.get("/wa/qr")
def wa_qr(request: Request, format: str = "image"):
    user, red = login_required(request)
    if red:
        return red
    if not user["merchant_session"]:
        return Response(status_code=404)
    if WA_GATEWAY == "mpwa":
        out = mpwa_qr(user["merchant_session"])
        qr = (out.get("body") or {}).get("qrcode", "")
        if not qr:
            return Response(status_code=502)
        import base64 as _b64
        data = qr.split(",", 1)[1] if "," in qr else qr
        try:
            raw = _b64.b64decode(data)
        except Exception:
            return Response(status_code=502)
        return Response(content=raw, media_type="image/png")
    try:
        with waha_client() as c:
            r = c.get(f"/api/{user['merchant_session']}/auth/qr", params={"format": format})
    except Exception:
        return Response(status_code=502)
    if r.status_code != 200:
        return Response(content=r.content, status_code=r.status_code,
                        media_type=r.headers.get("content-type", "application/json"))
    return Response(content=r.content, media_type=r.headers.get("content-type", "image/png"))


@app.post("/wa/pairing")
def wa_pairing(request: Request, phone: str = Form("")):
    user, red = login_required(request)
    if red:
        return red
    if not user["merchant_session"]:
        return JSONResponse({"ok": False, "error": "Nomor bot belum tersimpan."}, 400)
    if WA_GATEWAY == "mpwa":
        target = norm_phone(phone) or user["merchant_session"]
        out = mpwa_pairing(target)
        if not out.get("ok"):
            return JSONResponse({"ok": False, "error": out.get("error", "Gagal meminta kode.")}, 502)
        mpwa_webhook(target, _n8n_mpwa_webhook_default())
        return JSONResponse({"ok": True, "body": {"code": out["code"]},
                             "message": "Masukkan kode ini di WhatsApp ponsel."})
    target = norm_phone(phone) or user["merchant_session"]
    try:
        with waha_client() as c:
            r = c.post(f"/api/{user['merchant_session']}/auth/request-code", json={"phoneNumber": target})
    except Exception:
        return JSONResponse({"ok": False, "error": "WAHA tidak terjangkau."}, 502)
    try:
        body = r.json()
    except Exception:
        body = {"text": r.text[:200]}
    return JSONResponse({"ok": r.status_code in (200, 201), "http": r.status_code, "body": body})


def hmac_compare(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


# ---------------------------------------------------------------- admin
@app.get("/admin")
def admin_home(request: Request):
    _, red = require_admin(request)
    return red or RedirectResponse("/admin/users", status_code=303)


@app.get("/admin/users", response_class=HTMLResponse)
def admin_users(request: Request, info: str = ""):
    user, red = require_admin(request)
    if red:
        return red
    rows = []
    with db() as c:
        daftar = [dict(r) for r in c.execute("SELECT * FROM users ORDER BY id")]
    for r in daftar:
        d = r
        d["status"] = status_akun(d)
        d["langganan_wib"] = waktu_wib(d.get("langganan_expires_at")) if d.get("langganan_expires_at") else "-"
        k = info_kuota(d)  # FIX: pakai info_kuota yang sama dengan dashboard (sinkron periode)
        d["paket_nama"] = k.get("paket_nama") or "-"
        d["kuota_tampil"] = f"{ribuan(k.get('terpakai') or 0)} dari {ribuan(k.get('limit') or 0)}" if k.get("limit") else "-"
        d["kuota_detail"] = k  # untuk popup JSON
        rows.append(d)
    paket_list = [dict(p, harga_tampil=rupiah(p["harga_bulan"]), kuota_tampil=ribuan(p["limit_pesan_bulan"]))
                  for p in daftar_paket(aktif_only=True)]
    return templates.TemplateResponse(
        "admin_users.html",
        {"request": request, "user": user, "users": rows, "paket_list": paket_list, "info": info},
    )


@app.post("/admin/users")
def admin_users_create(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    langganan_hari: str = Form("0"),
    paket_id: str = Form(""),
    is_admin: str = Form(""),
):
    user, red = require_admin(request)
    if red:
        return JSONResponse({"ok": False, "error": "Tidak berwenang."}, 403)
    username = username.strip().lower()
    errors = []
    if not re.fullmatch(r"[a-z0-9_.-]{3,32}", username):
        errors.append("Username 3-32 karakter (huruf kecil, angka, titik, garis).")
    if len(password) < 8:
        errors.append("Password minimal 8 karakter.")
    try:
        hari = max(0, int(re.sub(r"\D", "", langganan_hari) or 0))
    except Exception:
        hari = 0
        errors.append("Masa langganan harus angka.")
    # Paket opsional: bila dipilih, pakai masa langganan dari paket (menimpa isian hari).
    paket = None
    _pid = (paket_id or "").strip()
    if _pid.isdigit():
        paket = ambil_paket(paket_id=int(_pid))
        if not paket:
            errors.append("Paket yang dipilih tidak ditemukan.")
        else:
            hari = int(paket["masa_langganan_hari"] or 0)
    if errors:
        return JSONResponse({"ok": False, "error": " ".join(errors)}, 400)

    salt, dk = hash_password(password)
    sekarang = datetime.now(timezone.utc)
    trial = (sekarang + timedelta(hours=TRIAL_HOURS)).isoformat()
    langganan = (sekarang + timedelta(days=hari)).isoformat() if hari else None
    try:
        with db() as c:
            cur = c.execute(
                "INSERT INTO users (username, password_hash, salt, created_at, trial_expires_at,"
                " langganan_expires_at, is_admin, aktif) VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
                (username, dk, salt, now_iso(), trial, langganan, 1 if is_admin else 0),
            )
            # Paket dipilih -> catat langganan aktif langsung (bukan sekadar trial).
            if paket:
                c.execute(
                    "INSERT INTO langganan (user_id, paket_id, status, sumber, mulai_at, berakhir_at,"
                    " dibayar_at, nominal, mata_uang, catatan, dibuat_at, diperbarui_at)"
                    " VALUES (?, ?, 'aktif', 'manual', ?, ?, ?, ?, 'IDR', ?, ?, ?)",
                    (cur.lastrowid, paket["id"], now_iso(), langganan, now_iso(),
                     int(paket["harga_bulan"] or 0), "paket " + paket["nama"], now_iso(), now_iso()),
                )
    except sqlite3.IntegrityError:
        return JSONResponse({"ok": False, "error": "Username sudah dipakai."}, 400)
    if paket:
        return JSONResponse({"ok": True, "message": f"Pengguna {username} ditambahkan dengan {paket['nama']}."})
    return JSONResponse({"ok": True, "message": f"Pengguna {username} berhasil ditambahkan."})


@app.get("/admin/users/{uid}", response_class=HTMLResponse)
def admin_user_detail(request: Request, uid: int, info: str = ""):
    user, red = require_admin(request)
    if red:
        return red
    with db() as c:
        row = c.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    if not row:
        return RedirectResponse("/admin/users", status_code=303)
    d = dict(row)
    d["status"] = status_akun(row)
    d["dibuat_wib"] = waktu_wib(d.get("created_at"))
    d["trial_wib"] = waktu_wib(d.get("trial_expires_at"))
    d["langganan_wib"] = waktu_wib(d.get("langganan_expires_at")) if d.get("langganan_expires_at") else "belum ada"
    def _wib_input(iso):
        dd = _dt(iso)
        if not dd:
            return ""
        return dd.astimezone(WIB).strftime("%Y-%m-%dT%H:%M:%S")
    d["trial_input"] = _wib_input(d.get("trial_expires_at"))
    d["langganan_input"] = _wib_input(d.get("langganan_expires_at"))
    sesi = d.get("nomor_bot") or d.get("merchant_session") or ""
    merchant = read_merchant(sesi) if sesi else None
    wa = wa_gateway_status(sesi) if sesi else {"status": "BELUM_DIBUAT"}
    kuota = info_kuota(d)
    lg = langganan_aktif_terakhir(d["id"])
    paket_saya = ambil_paket(paket_id=(lg or {}).get("paket_id")) if lg else None
    riwayat = []
    with db() as c:
        for r in c.execute("SELECT * FROM pembayaran WHERE user_id = ? ORDER BY id DESC LIMIT 10", (uid,)):
            p = dict(r)
            p["badge"], p["keterangan"] = status_pembayaran_teks(p)
            p["waktu"] = waktu_wib(p["dibuat_at"])
            p["nominal_tampil"] = rupiah(p["nominal"])
            riwayat.append(p)
    return templates.TemplateResponse(
        "admin_user_detail.html",
        {"request": request, "user": user, "u": d, "merchant": merchant, "wa": wa,
         "kuota": kuota, "paket_saya": paket_saya, "lg": lg, "riwayat": riwayat, "info": info},
    )


def _admin_butuh_json(request: Request, format: str) -> bool:
    """True bila pemanggil popup ingin JSON (query ?format=json atau Accept: application/json)."""
    if (format or "").strip().lower() == "json":
        return True
    return "application/json" in (request.headers.get("accept") or "").lower()


def _admin_json_ditolak(red):
    """Ubah penolakan require_admin menjadi JSON agar fetch popup tidak reload halaman.

    require_admin mengembalikan RedirectResponse (/login) bila belum login dan
    HTMLResponse 403 bila bukan admin; petakan keduanya ke JSON di sini.
    """
    if isinstance(red, RedirectResponse):
        return JSONResponse({"ok": False, "error": "Belum login."}, 401)
    return JSONResponse({"ok": False, "error": "Tidak berwenang."}, 403)


@app.get("/admin/users/{uid}/json")
def admin_user_json(request: Request, uid: int):
    """JSON detail user untuk popup admin (admin-only).

    Memakai ulang fungsi tampilan yang sama dengan halaman detail
    (waktu_wib / rupiah / status_pembayaran_teks / info_kuota) supaya format
    WIB Indonesia dan rupiah identik dengan halaman HTML.
    """
    user, red = require_admin(request)
    if red:
        return _admin_json_ditolak(red)
    with db() as c:
        row = c.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    if not row:
        return JSONResponse({"ok": False, "error": "Pengguna tidak ditemukan."}, 404)
    d = dict(row)
    sesi = d.get("nomor_bot") or d.get("merchant_session") or ""
    try:
        merchant_raw = read_merchant(sesi) if sesi else None
    except Exception:
        merchant_raw = None  # Postgres merchant tak terbaca -> merchant: null, endpoint tetap 200
    try:
        wa = wa_gateway_status(sesi) if sesi else {"status": "BELUM_DIBUAT"}
    except Exception:
        wa = {"status": "TIDAK_TERSEDIA"}
    kuota = info_kuota(d)
    lg = langganan_aktif_terakhir(d["id"])
    paket = ambil_paket(paket_id=(lg or {}).get("paket_id")) if lg and lg.get("paket_id") else None
    paket_nama = (paket or {}).get("nama") or ("uji coba" if (lg or {}).get("status") == "trial" else "-")
    limit = kuota.get("limit") or 0
    kuota_tampil = f"{ribuan(kuota.get('terpakai') or 0)} dari {ribuan(limit)}" if limit else "-"
    riwayat = []
    with db() as c:
        for r in c.execute("SELECT * FROM pembayaran WHERE user_id = ? ORDER BY id DESC LIMIT 10", (uid,)):
            p = dict(r)
            badge, _keterangan = status_pembayaran_teks(p)
            riwayat.append({
                "waktu": waktu_wib(p.get("dibuat_at")),
                "nominal_tampil": rupiah(p.get("nominal")),
                "kode_pembayaran": p.get("kode_pembayaran") or "",
                "badge": badge,
            })
    merchant = None
    if merchant_raw:
        merchant = {
            "session": merchant_raw.get("session") or sesi,
            "nama_toko": merchant_raw.get("nama_toko") or "",
            "admin_wa": merchant_raw.get("admin_wa") or "",
            "spreadsheet_id": merchant_raw.get("spreadsheet_id") or "",
            "wa_status": (wa or {}).get("status") or "-",
        }
    return JSONResponse({"ok": True, "user": {
        "id": d["id"],
        "username": d.get("username") or "",
        "status": status_akun(row),
        "is_admin": bool(d.get("is_admin")),
        "aktif": bool(d.get("aktif")),
        "dibuat_wib": waktu_wib(d.get("created_at")),
        "trial_wib": waktu_wib(d.get("trial_expires_at")),
        "langganan_wib": waktu_wib(d.get("langganan_expires_at")) if d.get("langganan_expires_at") else "belum ada",
        "paket_nama": paket_nama,
        "kuota_tampil": kuota_tampil,
        "merchant_session": sesi,
    }, "merchant": merchant, "kuota": {
        "terpakai": kuota.get("terpakai") or 0,
        "limit": limit,
        "sisa": kuota.get("sisa") or 0,
        "keadaan": kuota.get("keadaan") or "aman",
    }, "riwayat": riwayat})


@app.post("/admin/users/{uid}/edit")
def admin_user_edit(
    request: Request,
    uid: int,
    username: str = Form(...),
    password: str = Form(""),
    trial_expires_at: str = Form(""),
    langganan_expires_at: str = Form(""),
    is_admin: str = Form(""),
    aktif: str = Form(""),
):
    user, red = require_admin(request)
    if red:
        return JSONResponse({"ok": False, "error": "Tidak berwenang."}, 403)
    with db() as c:
        row = c.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    if not row:
        return JSONResponse({"ok": False, "error": "Pengguna tidak ditemukan."}, 404)

    username = username.strip().lower()
    if not re.fullmatch(r"[a-z0-9_.-]{3,32}", username):
        return JSONResponse({"ok": False, "error": "Username tidak sesuai format."}, 400)
    if password and len(password) < 8:
        return JSONResponse({"ok": False, "error": "Password baru minimal 8 karakter."}, 400)

    def norm_waktu(s: str):
        s = (s or "").strip()
        if not s:
            return None
        try:
            # Input admin dianggap WIB, simpan sebagai UTC
            lokal = datetime.fromisoformat(s)
            if lokal.tzinfo is None:
                lokal = lokal.replace(tzinfo=WIB)
            return lokal.astimezone(timezone.utc).isoformat()
        except Exception:
            return "GAGAL"

    trial = norm_waktu(trial_expires_at)
    langganan = norm_waktu(langganan_expires_at)
    if trial == "GAGAL" or langganan == "GAGAL":
        return JSONResponse({"ok": False, "error": "Format waktu tidak valid. Gunakan YYYY-MM-DDTHH:MM:SS."}, 400)
    trial = trial or row["trial_expires_at"]
    # FIX akar drift 2026-10-09: input langganan KOSONG = PERTAHANKAN nilai lama,
    # tidak menulis NULL. Sebelumnya norm_waktu("") = None -> users.langganan_expires_at
    # jadi NULL padahal langganan.berakhir_at + wa_merchant.berlaku_sampai tetap terisi
    # (blok sinkron di bawah), sehingga panel bilang expired tapi bot WA tetap jalan.
    # Admin tetap mengosongkan masa aktif lewat tombol lain bila perlu; di form ini
    # kosong sengaja diartikan "tidak diubah" untuk mencegah drift.
    langganan = langganan or row["langganan_expires_at"]

    with db() as c:
        if password:
            salt, dk = hash_password(password)
            c.execute(
                "UPDATE users SET username = ?, password_hash = ?, salt = ?, trial_expires_at = ?,"
                " langganan_expires_at = ?, is_admin = ?, aktif = ? WHERE id = ?",
                (username, dk, salt, trial, langganan, 1 if is_admin else 0, 1 if aktif else 0, uid),
            )
        else:
            c.execute(
                "UPDATE users SET username = ?, trial_expires_at = ?, langganan_expires_at = ?,"
                " is_admin = ?, aktif = ? WHERE id = ?",
                (username, trial, langganan, 1 if is_admin else 0, 1 if aktif else 0, uid),
            )
    # FIX akar 2026-10-09: blok lama menulis `langganan.berakhir_at = langganan or trial`,
    # yang bisa MENURUNKAN masa aktif (mis. langganan kosong -> berakhir_at ikut trial lama)
    # dan membuat drift panel<->engine. Sekarang cukup panggil rekonsiliasi_masa_aktif, yang
    # mengambil nilai MAX tz-aware dan tidak pernah menurunkan masa aktif.
    try:
        with db() as c3:
            u_fresh = c3.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
        if u_fresh:
            rekonsiliasi_masa_aktif(dict(u_fresh))
    except Exception:
        pass
    return JSONResponse({"ok": True, "message": "Perubahan akun tersimpan."})


@app.get("/admin/api/rekonsiliasi-dryrun")
def admin_rekonsiliasi_dryrun(request: Request):
    """FIX 3 2026-10-09: diagnostik READ-ONLY (admin-only). Mengembalikan daftar user yang
    drift antara users.langganan_expires_at dan MAX(trial_expires_at, langganan.berakhir_at)
    TANPA mengubah data apa pun. Untuk bukti & deteksi dini drift panel<->engine."""
    user, red = require_admin(request)
    if red:
        return JSONResponse({"ok": False, "error": "Tidak berwenang."}, 403)
    try:
        drift = daftar_drift_masa_aktif()
    except Exception:
        return JSONResponse({"ok": False, "error": "Gagal membaca data drift."}, 500)
    drift_engine = daftar_drift_engine()
    return JSONResponse({"ok": True, "jumlah_drift": len(drift), "drift": drift,
                         "jumlah_drift_engine": len(drift_engine), "drift_engine": drift_engine,
                         "diperiksa_at": now_iso()})


@app.post("/admin/users/{uid}/delete")
def admin_user_delete(request: Request, uid: int, format: str = ""):
    user, red = require_admin(request)
    ingin_json = _admin_butuh_json(request, format)
    if red:
        return _admin_json_ditolak(red) if ingin_json else red
    if uid == user["id"]:
        if ingin_json:
            return JSONResponse({"ok": False, "error": "Admin tidak bisa menghapus dirinya sendiri."}, 400)
        return RedirectResponse("/admin/users", status_code=303)  # admin tidak bisa menghapus dirinya sendiri
    with db() as c:
        ada = c.execute("SELECT id, username FROM users WHERE id = ?", (uid,)).fetchone()
        if not ada and ingin_json:
            return JSONResponse({"ok": False, "error": "Pengguna tidak ditemukan."}, 404)
        nama = ada["username"] if ada else str(uid)
        c.execute("DELETE FROM auth_tokens WHERE user_id = ?", (uid,))
        c.execute("DELETE FROM users WHERE id = ?", (uid,))
    if ingin_json:
        return JSONResponse({"ok": True, "message": f"Pengguna {nama} dihapus."})
    return RedirectResponse("/admin/users", status_code=303)


@app.get("/admin/subscription", response_class=HTMLResponse)
def admin_subscription(request: Request):
    user, red = require_admin(request)
    if red:
        return red
    s = get_settings()
    try:
        v = int(re.sub(r"\D", "", s['harga_langganan']) or 0)
        s["harga"] = f"{v:,}".replace(",", ".")
    except Exception:
        s["harga"] = s["harga_langganan"]
    return templates.TemplateResponse("admin_subscription.html", {"request": request, "user": user, "s": s})


@app.post("/admin/subscription")
def admin_subscription_save(
    request: Request,
    nama_paket: str = Form(...),
    harga_langganan: str = Form(...),
    masa_langganan_hari: str = Form(...),
    mata_uang: str = Form(""),
):
    user, red = require_admin(request)
    if red:
        return JSONResponse({"ok": False, "error": "Tidak berwenang."}, 403)
    errors = []
    if not nama_paket.strip():
        errors.append("Nama paket wajib diisi.")
    if not re.fullmatch(r"\d+", harga_langganan.strip()):
        errors.append("Harga harus angka tanpa titik.")
    if not re.fullmatch(r"\d+", masa_langganan_hari.strip()):
        errors.append("Masa berlaku harus angka.")
    if errors:
        return JSONResponse({"ok": False, "error": " ".join(errors)}, 400)
    set_setting("nama_paket", nama_paket.strip())
    set_setting("harga_langganan", harga_langganan.strip())
    set_setting("masa_langganan_hari", masa_langganan_hari.strip())
    set_setting("mata_uang", mata_uang.strip() or "Rp")
    return JSONResponse({"ok": True, "message": "Pengaturan biaya langganan tersimpan."})


# ================================================================ FASE 1: paket, langganan, pembayaran
BULAN_ID = ["Januari", "Februari", "Maret", "April", "Mei", "Juni",
            "Juli", "Agustus", "September", "Oktober", "November", "Desember"]
TRIAL_KUOTA = 30  # kuota balasan bot selama masa uji coba (free tier)
FREE_TIER_HARI = 3  # free 30 berlaku 3 hari sejak daftar (created_at), setelah itu sisa di-0-kan
FREE_TIER_TARIF = 500  # PAYG free tier selalu 500/balasan
UPLOAD_DIR = os.path.join(DATA_DIR, "bukti")
MAKS_UNGGAH = 5 * 1024 * 1024  # 5 MB

PAKET_SEED = (
    ("kios", "Kios", 299000, 30, 1500000, 1000, 1,
     "Cocok untuk toko yang baru mulai melayani pelanggan lewat WhatsApp.", 1, 1),
    ("toko", "Toko", 499000, 30, 4500000, 3000, 1,
     "Untuk toko dengan ramai pertanyaan produk setiap hari.", 1, 2),
    ("gerai", "Gerai", 599000, 30, 9000000, 5000, 1,
     "Kapasitas terbesar untuk toko yang sudah punya banyak pelanggan.", 1, 3),
)


def rupiah(nilai) -> str:
    try:
        return "Rp" + f"{int(nilai):,}".replace(",", ".")
    except Exception:
        return "Rp0"


def ribuan(nilai) -> str:
    try:
        return f"{int(nilai):,}".replace(",", ".")
    except Exception:
        return "0"


WIB = timezone(timedelta(hours=7))


def _dt(nilai):
    if not nilai:
        return None
    try:
        v = datetime.fromisoformat(str(nilai).replace("Z", "+00:00"))
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def tanggal_id(iso) -> str:
    d = _dt(iso)
    if not d:
        return "-"
    d = d.astimezone(WIB)
    return f"{d.day} {BULAN_ID[d.month - 1]} {d.year}"


def waktu_wib(iso) -> str:
    d = _dt(iso)
    if not d:
        return "-"
    wib = d.astimezone(WIB)
    return f"{wib.day} {BULAN_ID[wib.month - 1]} {wib.year}, {wib.hour:02d}.{wib.minute:02d} WIB"


def tanggal_wib(iso) -> str:
    """Tanggal saja dalam WIB: '29 September 2026'."""
    d = _dt(iso)
    if not d:
        return "-"
    d = d.astimezone(WIB)
    return f"{d.day} {BULAN_ID[d.month - 1]} {d.year}"


def _ensure_payg_schema(c=None) -> None:
    """Buat tabel payg_topup & kolom payg_saldo_rupiah idempoten. Dipanggil dari init & runtime."""
    close = False
    if c is None:
        c = db()
        close = True
        c = c.__enter__()
    try:
        c.execute("""CREATE TABLE IF NOT EXISTS payg_topup (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            kode TEXT UNIQUE NOT NULL,
            nominal INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'menunggu',
            ref_eksternal TEXT,
            payload_eksternal TEXT,
            dibuat_at TEXT NOT NULL,
            diputuskan_at TEXT
        )""")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_payg_kode ON payg_topup(kode)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_payg_user_status ON payg_topup(user_id, status)")
        kolom = {r[1] for r in c.execute("PRAGMA table_info(users)")}
        if "payg_saldo_rupiah" not in kolom:
            c.execute("ALTER TABLE users ADD COLUMN payg_saldo_rupiah INTEGER DEFAULT 0")
        # wa_merchant pg column: try add via pg (best effort)
        try:
            import psycopg as _pg
            dsn = PG_DSN
            conn = _pg.connect(dsn, connect_timeout=5) if dsn else _pg.connect(connect_timeout=5)
            with conn as cc:
                cc.execute("ALTER TABLE wa_merchant ADD COLUMN IF NOT EXISTS payg_saldo_rupiah BIGINT DEFAULT 0")
                cc.execute("ALTER TABLE wa_merchant ADD COLUMN IF NOT EXISTS payg_saldo_updated_at TIMESTAMPTZ")
            conn.close()
        except Exception:
            pass
    finally:
        if close:
            try:
                c.__exit__(None, None, None)
            except: pass

def _ensure_alamat_schema():
    try:
        with pg_conn() as conn:
            conn.execute("ALTER TABLE wa_merchant ADD COLUMN IF NOT EXISTS alamat_jalan TEXT DEFAULT ''")
            conn.execute("ALTER TABLE wa_merchant ADD COLUMN IF NOT EXISTS alamat_kelurahan TEXT DEFAULT ''")
            conn.execute("ALTER TABLE wa_merchant ADD COLUMN IF NOT EXISTS alamat_kecamatan TEXT DEFAULT ''")
            conn.execute("ALTER TABLE wa_merchant ADD COLUMN IF NOT EXISTS alamat_kota TEXT DEFAULT ''")
            conn.execute("ALTER TABLE wa_merchant ADD COLUMN IF NOT EXISTS alamat_provinsi TEXT DEFAULT ''")
            conn.execute("ALTER TABLE wa_merchant ADD COLUMN IF NOT EXISTS alamat_kodepos TEXT DEFAULT ''")
            conn.execute("ALTER TABLE wa_merchant ADD COLUMN IF NOT EXISTS alamat_catatan TEXT DEFAULT ''")
            conn.execute("ALTER TABLE wa_merchant ADD COLUMN IF NOT EXISTS rajaongkir_origin_id TEXT DEFAULT ''")
            conn.execute("ALTER TABLE wa_merchant ADD COLUMN IF NOT EXISTS rajaongkir_origin_label TEXT DEFAULT ''")
            conn.execute("ALTER TABLE wa_merchant ADD COLUMN IF NOT EXISTS kurir_pilihan TEXT DEFAULT ''")
    except Exception:
        pass

def tarif_payg_per_balasan(user) -> int:
    """Tarif PAYG: harga//limit HANYA jika paket aktif dan belum kedaluwarsa.
    Expired → free tier abadi @500 (sesuai permintaan: paket expired langsung jadi free tier).
    Free tier PAYG selalu 500, tidak peduli 3-hari free masih ada/habis."""
    try:
        u = dict(user) if not isinstance(user, dict) else user
        lg = langganan_aktif_terakhir(u.get("id"))
        if not lg or lg.get("status") != "aktif":
            return FREE_TIER_TARIF
        berakhir = lg.get("berakhir_at")
        if berakhir:
            try:
                from datetime import datetime, timezone
                dt = datetime.fromisoformat(str(berakhir).replace("Z","+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                if dt < datetime.now(timezone.utc):
                    return FREE_TIER_TARIF
            except Exception:
                pass
        paket = ambil_paket(paket_id=lg.get("paket_id")) if lg and lg.get("paket_id") else None
        if paket and paket.get("limit_pesan_bulan") and paket.get("harga_bulan"):
            lim = int(paket["limit_pesan_bulan"] or 0)
            hrg = int(paket["harga_bulan"] or 0)
            if lim > 0 and hrg > 0:
                return max(1, hrg // lim)
    except Exception:
        pass
    return FREE_TIER_TARIF

def estimasi_balas(payg_saldo, tarif) -> int:
    try:
        s = int(payg_saldo or 0)
        t = int(tarif or 500)
        if t <= 0:
            return 0
        return s // t
    except Exception:
        return 0

_payg_buat_rl: dict[int, list[float]] = {}  # user_id -> timestamps

def _kode_payg_baru(c) -> str:
    for _ in range(60):
        kode = f"PAYG-{secrets.randbelow(9000)+1000}"
        if not c.execute("SELECT 1 FROM payg_topup WHERE kode = ?", (kode,)).fetchone() and not c.execute("SELECT 1 FROM payg_topup WHERE kode_pembayaran = ?", (kode,)).fetchone():
            return kode
    return "PAYG-" + secrets.token_hex(4).upper()

def _baca_payg_saldo_pg(session: str):
    """Saldo PAYG otoritatif dari engine (PG wa_merchant). None bila tak terbaca.

    FIX 2026-10-26: engine memotong saldo HANYA di PG. Panel wajib membaca PG sebagai
    sumber kebenaran, kalau tidak angka di panel basi dan bisa menimpa potongan engine.
    """
    if not session:
        return None
    try:
        with pg_conn() as conn:
            row = conn.execute(
                "SELECT payg_saldo_rupiah FROM wa_merchant WHERE session = %s", (session,)
            ).fetchone()
        if not row or row[0] is None:
            return None
        return int(row[0])
    except Exception:
        return None


def _kredit_payg(user_id: int, session: str, nominal: int, kode: str):
    """Kredit topup idempoten di PG (otoritatif), lalu salin saldo aktual ke SQLite panel.

    `payg_topup_kredit` jadi ledger idempotensi di PG. Jika status SQLite sudah diterima
    tetapi koneksi putus setelah commit PG, retry melihat kode yang sama dan tidak dobel kredit.
    """
    if not session or not kode:
        return None
    saldo = None
    try:
        with pg_conn() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS payg_topup_kredit ("
                "kode TEXT PRIMARY KEY, session TEXT NOT NULL, nominal BIGINT NOT NULL, credited_at TIMESTAMPTZ NOT NULL DEFAULT now())"
            )
            baru = conn.execute(
                "INSERT INTO payg_topup_kredit (kode, session, nominal) VALUES (%s,%s,%s) "
                "ON CONFLICT (kode) DO NOTHING RETURNING kode",
                (str(kode), session, int(nominal or 0)),
            ).fetchone()
            if baru:
                row = conn.execute(
                    "UPDATE wa_merchant SET payg_saldo_rupiah = COALESCE(payg_saldo_rupiah,0) + %s,"
                    " payg_saldo_updated_at = now() WHERE session = %s RETURNING payg_saldo_rupiah",
                    (int(nominal or 0), session),
                ).fetchone()
            else:
                ledger = conn.execute(
                    "SELECT session, nominal FROM payg_topup_kredit WHERE kode = %s", (str(kode),)
                ).fetchone()
                if not ledger or str(ledger[0]) != str(session) or int(ledger[1]) != int(nominal or 0):
                    raise RuntimeError("topup ledger mismatch")
                row = conn.execute(
                    "SELECT payg_saldo_rupiah FROM wa_merchant WHERE session = %s", (session,)
                ).fetchone()
            if not row or row[0] is None:
                raise RuntimeError("merchant PAYG balance row missing")
            saldo = int(row[0])
    except Exception:
        return None
    try:
        with db() as c:
            c.execute("UPDATE users SET payg_saldo_rupiah = ? WHERE id = ?", (saldo, int(user_id)))
    except Exception:
        pass
    return saldo


def _selesaikan_topup_payg(user_id: int, session: str, nominal: int, kode: str, payload: str = ""):
    """Kredit PG idempoten dulu, baru tandai SQLite diterima.

    Bila proses mati setelah PG commit, retry menemukan ledger kode yang sama (tidak double)
    lalu tetap dapat menyelesaikan status topup. Bila PG gagal, status tetap pending.
    """
    saldo = _kredit_payg(user_id, session, nominal, kode)
    if saldo is None:
        return None
    try:
        with db() as c:
            c.execute(
                "UPDATE payg_topup SET status='diterima', diputuskan_at=COALESCE(diputuskan_at,?),"
                " payload_eksternal=COALESCE(?,payload_eksternal) WHERE kode=? AND status!='diterima'",
                (now_iso(), payload or None, str(kode)),
            )
    except Exception:
        # PG ledger tetap aman; polling/webhook ulang akan menandai status tanpa kredit ganda.
        return None
    return saldo


def _sinkron_payg_dari_pg(user_id: int) -> None:
    """Tarik saldo PG → SQLite panel. Jangan menimpa saldo engine dari cache SQLite."""
    try:
        with db() as c:
            row = c.execute(
                "SELECT merchant_session, nomor_bot FROM users WHERE id = ?", (int(user_id),)
            ).fetchone()
        sesi = ((row["merchant_session"] or row["nomor_bot"] or "") if row else "")
        saldo = _baca_payg_saldo_pg(sesi)
        if saldo is None:
            return
        with db() as c:
            c.execute("UPDATE users SET payg_saldo_rupiah = ? WHERE id = ?", (saldo, int(user_id)))
    except Exception:
        pass


def init_db_fase1() -> None:
    """Tabel baru fase 1. Semua perubahan bersifat tambah, tidak ada kolom lama yang dihapus."""
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS paket (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kode TEXT UNIQUE NOT NULL,
            nama TEXT NOT NULL,
            harga_bulan INTEGER NOT NULL,
            mata_uang TEXT NOT NULL DEFAULT 'IDR',
            masa_langganan_hari INTEGER NOT NULL DEFAULT 30,
            limit_token_bulan INTEGER NOT NULL DEFAULT 0,
            limit_pesan_bulan INTEGER NOT NULL DEFAULT 0,
            limit_merchant_wa INTEGER NOT NULL DEFAULT 1,
            deskripsi TEXT,
            aktif INTEGER NOT NULL DEFAULT 1,
            urutan INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS langganan (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            paket_id INTEGER,
            status TEXT NOT NULL DEFAULT 'menunggu_pembayaran',
            sumber TEXT NOT NULL DEFAULT 'manual',
            mulai_at TEXT NOT NULL,
            berakhir_at TEXT NOT NULL,
            dibayar_at TEXT,
            nominal INTEGER NOT NULL DEFAULT 0,
            mata_uang TEXT NOT NULL DEFAULT 'IDR',
            invoice_ref TEXT,
            catatan TEXT,
            dibuat_at TEXT NOT NULL,
            diperbarui_at TEXT NOT NULL)""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_langganan_user ON langganan(user_id, status)")
        c.execute("""CREATE TABLE IF NOT EXISTS pembayaran (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            langganan_id INTEGER,
            user_id INTEGER NOT NULL,
            metode TEXT NOT NULL DEFAULT 'transfer_manual',
            nominal INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'menunggu',
            bukti_path TEXT,
            kode_pembayaran TEXT,
            ref_eksternal TEXT,
            payload_eksternal TEXT,
            catatan TEXT,
            diverifikasi_oleh TEXT,
            dibuat_at TEXT NOT NULL,
            diputuskan_at TEXT)""")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_pembayaran_kode ON pembayaran(kode_pembayaran)")
        c.execute("""CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            aktor TEXT NOT NULL,
            aksi TEXT NOT NULL,
            target TEXT,
            detail TEXT,
            ip TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS pemakaian_mirror (
            session TEXT NOT NULL,
            periode TEXT NOT NULL,
            total_token INTEGER NOT NULL DEFAULT 0,
            total_pesan INTEGER NOT NULL DEFAULT 0,
            sinkron_at TEXT,
            PRIMARY KEY (session, periode))""")
        c.execute("""CREATE TABLE IF NOT EXISTS pengalihan_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session TEXT NOT NULL,
            chat_id_masked TEXT,
            ringkasan TEXT,
            ts TEXT NOT NULL)""")
        kolom = {r[1] for r in c.execute("PRAGMA table_info(users)")}
        for nama, deklarasi in (("paket_id", "INTEGER"),
                                ("onboarding_step", "INTEGER DEFAULT 0"),
                                ("nama_merchant", "TEXT"),
                                ("nomor_admin", "TEXT"),
                                ("nomor_bot", "TEXT"),
                                ("link_spreadsheet", "TEXT")):
            if nama not in kolom:
                c.execute(f"ALTER TABLE users ADD COLUMN {nama} {deklarasi}")
        for kode, nama, harga, masa, limit_token, limit_pesan, limit_wa, deskripsi, aktif, urutan in PAKET_SEED:
            c.execute(
                "INSERT OR IGNORE INTO paket (kode, nama, harga_bulan, mata_uang, masa_langganan_hari,"
                " limit_token_bulan, limit_pesan_bulan, limit_merchant_wa, deskripsi, aktif, urutan, created_at)"
                " VALUES (?, ?, ?, 'IDR', ?, ?, ?, ?, ?, ?, ?, ?)",
                (kode, nama, harga, masa, limit_token, limit_pesan, limit_wa, deskripsi, aktif, urutan, now_iso()),
            )
        for k, v in SETTING_DEFAULT.items():
            c.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))
        _ensure_payg_schema(c)


def audit(aktor: str, aksi: str, target: str = "", detail: dict | None = None, ip: str = "") -> None:
    try:
        with db() as c:
            c.execute(
                "INSERT INTO audit_log (ts, aktor, aksi, target, detail, ip) VALUES (?, ?, ?, ?, ?, ?)",
                (now_iso(), aktor, aksi, target, json.dumps(detail or {}, ensure_ascii=False), ip),
            )
    except Exception:
        pass


def daftar_paket(aktif_only: bool = True) -> list:
    with db() as c:
        q = "SELECT * FROM paket" + (" WHERE aktif = 1" if aktif_only else "") + " ORDER BY urutan, id"
        return [dict(r) for r in c.execute(q)]


def ambil_paket(kode: str | None = None, paket_id: int | None = None):
    with db() as c:
        if paket_id:
            r = c.execute("SELECT * FROM paket WHERE id = ?", (paket_id,)).fetchone()
        else:
            r = c.execute("SELECT * FROM paket WHERE kode = ?", (kode or "",)).fetchone()
    return dict(r) if r else None


def langganan_aktif_terakhir(user_id: int):
    """Langganan yang BENAR-BENAR berlaku: prioritaskan status 'aktif' & belum kedaluwarsa.
    Jangan pernah ambil baris trial lama yang sudah lewat — itu bikin kuota & tarif PAYG salah.
    Bila tabel langganan tidak punya baris valid, pakai users.langganan_expires_at sebagai acuan."""
    sekarang = datetime.now(timezone.utc).isoformat()
    with db() as c:
        r = c.execute(
            "SELECT * FROM langganan WHERE user_id = ? AND status IN ('trial','aktif')"
            " AND berakhir_at IS NOT NULL AND berakhir_at > ?"
            " ORDER BY CASE WHEN status = 'aktif' THEN 0 ELSE 1 END, berakhir_at DESC, id DESC LIMIT 1",
            (user_id, sekarang),
        ).fetchone()
        if r:
            return dict(r)
        # fallback: pakai data users bila masa aktif masih berlaku (mis. baris langganan terhapus)
        u = c.execute(
            "SELECT paket_id, langganan_expires_at, trial_expires_at FROM users WHERE id = ?", (user_id,)
        ).fetchone()
    if not u:
        return None
    exp = u["langganan_expires_at"]
    if exp and _dt(exp) and _dt(exp) > datetime.now(timezone.utc):
        return {"user_id": user_id, "status": "aktif", "paket_id": u["paket_id"],
                "mulai_at": None, "berakhir_at": exp, "_dari_users": True}
    exp_t = u["trial_expires_at"]
    if exp_t and _dt(exp_t) and _dt(exp_t) > datetime.now(timezone.utc):
        return {"user_id": user_id, "status": "trial", "paket_id": u["paket_id"],
                "mulai_at": None, "berakhir_at": exp_t, "_dari_users": True}
    return None


def pemakaian_tercatat(session: str, sejak: str | None, user_id: int | None = None):
    """Jumlah balasan bot tercatat.
    - Paket berbayar: hitung per bulan kalender (periode = YYYY-MM-01).
    - Free tier (trial): hitung total sejak created_at tanpa reset bulanan — 30 cuma sekali.
      Diset via `sejak` berisi `created_at` + flag free detect di info_kuota, engine pakai limit==0 sudah PAYG."""
    if not session:
        return 0, "Nomor bot belum tersimpan, jadi catatan pemakaian bot belum ada."
    is_free_once = isinstance(sejak, str) and sejak.startswith("free:")
    if is_free_once:
        try:
            if user_id is None:
                return 0, ""
            with pg_conn() as conn:
                row = conn.execute(
                    "SELECT COALESCE(used,0) FROM wa_free_tier_usage WHERE user_id = %s",
                    (int(user_id),),
                ).fetchone()
            return int(row[0] or 0) if row else 0, ""
        except Exception:
            return 0, ("Catatan kuota free belum tersedia di sistem. "
                       "Angka pemakaian akan terisi setelah sinkronisasi aktif.")
    bulan_awal = __import__('datetime').datetime.now(__import__('datetime').timezone.utc).strftime("%Y-%m-01")  # bulan berjalan saja, bukan sejak trial
    try:
        with pg_conn() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(total_pesan), 0) FROM wa_pemakaian_bulanan"
                " WHERE session = %s AND periode = %s::date",
                (session, bulan_awal),
            ).fetchone()
        return int(row[0] or 0), ""
    except Exception:
        return 0, ("Catatan pemakaian bot belum tersedia di sistem. "
                   "Angka pemakaian akan terisi setelah pencatatan pemakaian bot aktif.")


def info_kuota(user) -> dict:
    """Kuota + PAYG. Free tier: 30 selama 3 hari sejak created_at, setelah 3 hari limit=0 (PAYG 500).
    Paket expired → langsung free tier (3-hari rule ikut created_at, bukan expired_at).
    Saat kuota habis (limit>0, sisa 0) → caller cek PAYG; pemotongan PAYG dilakukan engine."""
    u = dict(user)
    lg = langganan_aktif_terakhir(u["id"])
    paket = ambil_paket(paket_id=lg["paket_id"]) if lg and lg.get("paket_id") else None
    if lg and lg["status"] == "trial":
        # legacy trial baris — treat as free tier (3-hari rule masih berlaku via created_at)
        limit = _free_tier_sisa(u)[0]
        if limit == 0:
            limit = 0
        else:
            limit = TRIAL_KUOTA  # masih dalam 3 hari
    elif paket:
        limit = int(paket["limit_pesan_bulan"] or 0)
    else:
        # free tier abadi — 30 selama 3 hari, setelah itu 0
        limit, _ = _free_tier_sisa(u)
    sesi = u.get("nomor_bot") or u.get("merchant_session") or ""
    # free 1x: jangan reset bulanan — hitung total selama 3 hari free. Berbayar: bulanan.
    is_free_once = (limit == TRIAL_KUOTA and _free_tier_sisa(u)[0] > 0) or (limit == 0 and _free_tier_sisa(u)[0] == 0 and not paket and (not lg or lg.get("status") != "aktif"))
    if is_free_once:
        sejak = "free:" + (u.get("created_at") or "")
    else:
        sejak = (lg or {}).get("mulai_at") or u.get("created_at")
    terpakai, catatan = pemakaian_tercatat(sesi, sejak, u["id"])
    sisa = max(0, limit - terpakai)
    persen_sisa = int(round(sisa * 100 / limit)) if limit else 0
    if limit and sisa <= 0:
        keadaan = "habis"
    elif limit and persen_sisa <= 5:
        keadaan = "kritis"
    elif limit and persen_sisa <= 20:
        keadaan = "awas"
    else:
        keadaan = "aman"
    # PAYG fields
    try:
        _ensure_payg_schema()
    except Exception:
        pass
    try:
        payg_saldo = int(u.get("payg_saldo_rupiah") or 0)
    except Exception:
        payg_saldo = 0
    # PostgreSQL wa_merchant adalah sumber kebenaran karena engine melakukan pemotongan di sana.
    pg_saldo = _baca_payg_saldo_pg(sesi)
    if pg_saldo is not None:
        payg_saldo = pg_saldo
        # perbarui cache SQLite best-effort agar halaman lain konsisten
        try:
            with db() as c:
                c.execute("UPDATE users SET payg_saldo_rupiah = ? WHERE id = ?", (payg_saldo, u["id"]))
        except Exception:
            pass
    tarif_payg = tarif_payg_per_balasan(u)
    estimasi_payg = estimasi_balas(payg_saldo, tarif_payg)
    return {
        "limit": limit,
        "terpakai": terpakai,
        "sisa": sisa,
        "persen_sisa": persen_sisa,
        "keadaan": keadaan,
        "catatan": catatan,
        # saat trial, jangan tampilkan nama paket berbayar (menyesatkan: user lihat "Kios" padahal trial)
        "paket_nama": ("Masa uji coba" if lg and lg["status"] == "trial"
                       else ((paket or {}).get("nama") or "Free")),
        "status_langganan": (lg or {}).get("status") or "belum ada",
        "berakhir_at": (lg or {}).get("berakhir_at") or u.get("trial_expires_at"),
        "berakhir_tanggal": tanggal_wib((lg or {}).get("berakhir_at") or u.get("trial_expires_at")),
        "payg_saldo": payg_saldo,
        "tarif_payg": tarif_payg,
        "estimasi_payg": estimasi_payg,
        "payg_saldo_tampil": rupiah(payg_saldo),
    }


def pemakaian_banyak(sesi_list: list) -> dict:
    """Pemakaian untuk banyak nomor bot sekaligus (halaman admin)."""
    hasil = {}
    if not sesi_list:
        return hasil
    try:
        with pg_conn() as conn:
            rows = conn.execute(
                "SELECT session, COALESCE(SUM(total_pesan), 0) FROM wa_pemakaian_bulanan"
                " WHERE session = ANY(%s) GROUP BY session",
                (sesi_list,),
            ).fetchall()
        for s, n in rows:
            hasil[s] = int(n or 0)
    except Exception:
        pass
    return hasil


def pengalihan_ringkasan(session: str) -> dict:
    """Ringkasan pesan yang dialihkan ke admin dalam 7 hari terakhir."""
    if not session:
        return {"jumlah": 0, "terakhir": []}
    batas = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    with db() as c:
        jumlah = c.execute(
            "SELECT COUNT(*) FROM pengalihan_log WHERE session = ? AND ts >= ?", (session, batas)
        ).fetchone()[0]
        terakhir = []
        for r in c.execute(
            "SELECT ts, ringkasan FROM pengalihan_log WHERE session = ? ORDER BY ts DESC LIMIT 3",
            (session,),
        ):
            d = dict(r)
            d["waktu"] = waktu_wib(d.get("ts"))
            terakhir.append(d)
    return {"jumlah": int(jumlah or 0), "terakhir": terakhir}


def sinkron_limit_merchant(user) -> None:
    """Salin paket dan batasnya ke wa_merchant supaya bot bisa menegakkan kuota sendiri.
    FIX akar 2026-10-03: expiry = MAX(langganan.berakhir_at, trial_expires_at, langganan_expires_at); limit trial = TRIAL_KUOTA.
    FREE TIER 2026-10-20: expired → free abadi (tanpa expiry), kuota 30/3-hari via _free_tier_sisa; wa_merchant.berlaku_sampai = far-future bila free."""
    u = dict(user)
    sesi = u.get("nomor_bot") or u.get("merchant_session") or ""
    if not sesi:
        return
    lg = langganan_aktif_terakhir(u["id"])
    # FIX akar 2026-10-09: bandingkan sebagai datetime (tz-aware), BUKAN string ISO — string
    # dengan offset berbeda ('+07:00' vs '+00:00') salah bila dibandingkan leksikografis.
    # Hasil dinormalisasi ke ISO UTC supaya panel, langganan, dan engine selalu identik.
    _kandidat = [_dt((lg or {}).get("berakhir_at")),
                 _dt(u.get("langganan_expires_at")), _dt(u.get("trial_expires_at"))]
    _kandidat = [d for d in _kandidat if d]
    # free tier abadi: bila tidak ada langganan aktif dan free 3-hari (trial) sudah lewat,
    # jangan pakai MAX lama (akan None/expired) — set expiry jauh ke depan agar engine tidak BLOCK.
    adalah_free = (not lg) or (lg and lg.get("status") != "aktif")
    if adalah_free:
        # free abadi → berlaku_sampai = 10 tahun ke depan (engine gate expiry di-skip)
        expiry = (datetime.now(timezone.utc) + timedelta(days=365*10)).isoformat()
    else:
        expiry = max(_kandidat).astimezone(timezone.utc).isoformat() if _kandidat else now_iso()
    if lg and lg.get("status") == "trial":
        limit_pesan = _free_tier_sisa(u)[0]  # 30 selama 3 hari, 0 setelah 3 hari
        limit_token = 0
        paket_kode = "trial"
    else:
        paket = ambil_paket(paket_id=(lg or {}).get("paket_id")) if lg and lg.get("paket_id") else None
        if not paket:
            # free tier abadi: kuota dari _free_tier_sisa (3-hari), bukan 0 hard
            limit_pesan = _free_tier_sisa(u)[0]
            limit_token = 0
            paket_kode = "trial"
        else:
            limit_pesan = int(paket["limit_pesan_bulan"] or 0)
            limit_token = int(paket["limit_token_bulan"] or 0)
            paket_kode = paket["kode"]
    # PAYG tarif sinkron untuk engine (kuota habis → cek & potong saldo)
    try:
        tarif_payg = tarif_payg_per_balasan(u)
    except Exception:
        tarif_payg = FREE_TIER_TARIF
    try:
        with pg_conn() as conn:
            for dekl in ("user_id INTEGER", "paket_kode TEXT", "limit_token_bulan BIGINT",
                         "limit_pesan_bulan INTEGER", "berlaku_sampai TIMESTAMPTZ",
                         "payg_tarif_per_balasan INTEGER"):
                conn.execute(f"ALTER TABLE wa_merchant ADD COLUMN IF NOT EXISTS {dekl}")
            free_berakhir = None
            _created = _dt(u.get("created_at"))
            if _created:
                free_berakhir = (_created + timedelta(days=FREE_TIER_HARI)).astimezone(timezone.utc).isoformat()
            conn.execute(
                "CREATE TABLE IF NOT EXISTS wa_free_tier_usage ("
                "user_id INTEGER PRIMARY KEY, expires_at TIMESTAMPTZ NOT NULL, used INTEGER NOT NULL DEFAULT 0)"
            )
            if free_berakhir:
                conn.execute(
                    "INSERT INTO wa_free_tier_usage (user_id, expires_at) VALUES (%s,%s) "
                    "ON CONFLICT (user_id) DO NOTHING",
                    (u["id"], free_berakhir),
                )
            conn.execute(
                "UPDATE wa_merchant SET user_id = %s, paket_kode = %s, limit_token_bulan = %s,"
                " limit_pesan_bulan = %s, berlaku_sampai = %s, payg_tarif_per_balasan = %s WHERE session = %s",
                (u["id"], paket_kode, limit_token, limit_pesan, expiry, tarif_payg, sesi),
            )
    except Exception:
        pass  # jangan sampai ganggu pengguna; sinkron dicoba lagi pada perubahan berikutnya


def _masa_aktif_target(u: dict, lg: dict | None):
    """Nilai masa aktif tertinggi dari users.langganan_expires_at, users.trial_expires_at,
    dan langganan.berakhir_at (status trial/aktif). Kembalikan (datetime|None, str|None).

    FIX akar 2026-10-09: perbandingan WAJIB via datetime (tz-aware), BUKAN string — string ISO
    dengan offset berbeda (mis. '+07:00' vs '+00:00') salah bila dibandingkan leksikografis.
    Nilai kembalian SELALU dinormalisasi ke ISO UTC '+00:00' agar identik di semua jalur
    (users, langganan, engine) sehingga tidak lagi memicu drift waktu."""
    nilai = []
    for v in (u.get("langganan_expires_at"), u.get("trial_expires_at"),
              (lg or {}).get("berakhir_at")):
        d = _dt(v)
        if d:
            nilai.append(d)
    if not nilai:
        return None, None
    d = max(nilai).astimezone(timezone.utc)
    return d, d.isoformat()


def _engine_berlaku_sampai(sesi: str):
    """(datetime, iso-UTC) masa aktif yang sudah tercatat di engine (Postgres wa_merchant),
    atau (None, None) bila belum ada / sesi kosong / gagal baca. Dipakai agar rekonsiliasi
    tidak pernah MENURUNKAN masa aktif yang sudah aktif di engine (mencegah bot live mati)."""
    if not sesi:
        return None, None
    try:
        with pg_conn() as conn:
            row = conn.execute(
                "SELECT berlaku_sampai FROM wa_merchant WHERE session = %s", (sesi,)).fetchone()
    except Exception:
        return None, None
    if not row or not row[0]:
        return None, None
    d = _dt(row[0])
    if not d:
        return None, None
    d = d.astimezone(timezone.utc)
    return d, d.isoformat()


def rekonsiliasi_masa_aktif(user) -> dict:
    """FIX 2 2026-10-09: self-heal drift panel (SQLite users.langganan_expires_at) <-> engine
    (Postgres wa_merchant.berlaku_sampai). Ambil MAX(users.langganan_expires_at,
    users.trial_expires_at, langganan.berakhir_at aktif); bila users.langganan_expires_at
    NULL atau lebih kecil dari MAX -> tulis ulang. Lalu selalu sinkron ke wa_merchant.

    Idempoten: dipanggil berulang tidak mengubah apa pun bila sudah sinkron.
    Dipanggil dari /admin/users/{uid}/edit, /admin/users/{uid}/perpanjang,
    dan /admin/pembayaran/{id}/verifikasi (setelah blok sinkron yang ada).
    """
    u = dict(user)
    uid = u.get("id")
    if not uid:
        return {"user_id": None, "diperbarui": False}
    lg = langganan_aktif_terakhir(uid)
    target_dt, target = _masa_aktif_target(u, lg)
    # FIX 2b 2026-10-09: jangan pernah MENURUNKAN masa aktif yang sudah aktif di engine.
    # Bila wa_merchant.berlaku_sampai lebih besar dari target panel, pakai nilai engine
    # (self-heal dua arah) supaya rekonsiliasi tidak mematikan bot yang sedang jalan.
    eng_dt, eng_iso = _engine_berlaku_sampai(u.get("nomor_bot") or u.get("merchant_session") or "")
    if eng_dt and (target_dt is None or eng_dt > target_dt):
        target_dt, target = eng_dt, eng_iso
    lama = _dt(u.get("langganan_expires_at"))
    lama_iso = u.get("langganan_expires_at")
    diperbarui = False
    if target_dt and (lama is None or lama < target_dt):
        with db() as c:
            c.execute("UPDATE users SET langganan_expires_at = ? WHERE id = ?", (target, uid))
        u["langganan_expires_at"] = target
        diperbarui = True
    # FIX 2c 2026-10-09: normalisasi format langganan.berakhir_at ke ISO UTC yang sama
    # supaya baris `langganan` tidak lagi memakai '+07:00' (satu-satunya sisa sumber drift).
    if lg and lg.get("id"):
        _d = _dt(lg.get("berakhir_at"))
        if _d:
            _iso = _d.astimezone(timezone.utc).isoformat()
            if _iso != lg.get("berakhir_at"):
                with db() as c:
                    c.execute("UPDATE langganan SET berakhir_at = ?, diperbarui_at = ? WHERE id = ?",
                              (_iso, now_iso(), lg["id"]))
                lg["berakhir_at"] = _iso
    # Sinkron ke engine memakai nilai hasil rekonsiliasi (bila tidak diperbarui, tetap lama).
    sinkron_limit_merchant(u)
    return {"user_id": uid, "sebelum": lama_iso, "target": target, "diperbarui": diperbarui}


def daftar_drift_masa_aktif() -> list:
    """FIX 3 2026-10-09: deteksi drift tanpa mengubah apa pun. Untuk tiap user non-admin,
    bandingkan users.langganan_expires_at dengan MAX(trial_expires_at, langganan.berakhir_at).
    Baris yang users.langganan_expires_at NULL/kurang dari target dianggap drift."""
    hasil = []
    with db() as c:
        users = [dict(r) for r in c.execute(
            "SELECT * FROM users WHERE is_admin = 0 ORDER BY id")]
    for u in users:
        lg = langganan_aktif_terakhir(u["id"])
        target_dt, target = _masa_aktif_target(u, lg)
        lama = _dt(u.get("langganan_expires_at"))
        drift = bool(target_dt and (lama is None or lama < target_dt))
        if drift:
            hasil.append({
                "user_id": u["id"],
                "username": u.get("username"),
                "session": u.get("nomor_bot") or u.get("merchant_session") or "",
                "users_langganan_expires_at": u.get("langganan_expires_at"),
                "trial_expires_at": u.get("trial_expires_at"),
                "langganan_berakhir_at": (lg or {}).get("berakhir_at"),
                "langganan_status": (lg or {}).get("status"),
                "target_seharusnya": target,
                "selisih": "NULL" if lama is None else "LEBIH_KECIL",
            })
    return hasil


def daftar_drift_engine() -> list:
    """FIX 3 2026-10-09: deteksi drift panel<->ENGINE. Untuk tiap user non-admin, bandingkan
    wa_merchant.berlaku_sampai (engine, Postgres) dengan target panel MAX(langganan_expires_at,
    trial_expires_at, langganan.berakhir_at). TANPA mengubah apa pun. Bila engine tak terbaca,
    kembalikan daftar kosong (endpoint tetap 200)."""
    hasil = []
    try:
        with db() as c:
            users = [dict(r) for r in c.execute(
                "SELECT * FROM users WHERE is_admin = 0 ORDER BY id")]
        for u in users:
            sesi = u.get("nomor_bot") or u.get("merchant_session") or ""
            if not sesi:
                continue
            lg = langganan_aktif_terakhir(u["id"])
            _, target = _masa_aktif_target(u, lg)
            try:
                with pg_conn() as conn:
                    row = conn.execute(
                        "SELECT berlaku_sampai, aktif, limit_pesan_bulan FROM wa_merchant WHERE session = %s",
                        (sesi,)).fetchone()
            except Exception:
                row = None
            if row is None:
                continue
            berlaku, aktif_eng, limit_eng = row[0], row[1], row[2]
            berlaku_dt = _dt(berlaku)
            target_dt = _dt(target)
            sama = (berlaku_dt is not None and target_dt is not None
                    and abs((berlaku_dt - target_dt).total_seconds()) < 1)
            if not sama:
                hasil.append({
                    "user_id": u["id"],
                    "username": u.get("username"),
                    "session": sesi,
                    "target_panel": target,
                    "engine_berlaku_sampai": berlaku_dt.isoformat() if berlaku_dt else None,
                    "engine_aktif": aktif_eng,
                    "engine_limit_pesan_bulan": limit_eng,
                })
    except Exception:
        return hasil
    return hasil


def kode_pembayaran_baru(c) -> str:
    for _ in range(40):
        kode = f"UMK-{secrets.randbelow(9000) + 1000}"
        if not c.execute("SELECT 1 FROM pembayaran WHERE kode_pembayaran = ?", (kode,)).fetchone():
            return kode
    return "UMK-" + secrets.token_hex(3).upper()[:4]



# ---------------------------------------------------------------- GoPay QRIS helpers (FULL-QRIS)
def _gopay_headers() -> dict:
    h = {}
    if GOPAY_API_KEY:
        h["X-Api-Key"] = GOPAY_API_KEY
    return h


def buat_qris_gateway(amount: int, kode_pembayaran: str, attributes: dict | None = None) -> dict | None:
    """POST /api/v1/qris {amount, reference, use_unique_code} -> {qris_id, qr_string, amount, unique_code} atau None jika gateway down.
    Selalu minta use_unique_code=True supaya tiap QR beda nominal akhir (anti salah-klaim antar tagihan se-nominal)."""
    if not GOPAY_GATEWAY_URL or not GOPAY_API_KEY:
        return None
    try:
        # gateway menerima baik reference maupun kode; kirim keduanya untuk kompatibilitas
        payload = {"amount": int(amount), "reference": kode_pembayaran, "kode": kode_pembayaran,
                   "use_unique_code": True}
        if attributes:
            payload["attributes"] = attributes
        # timeout pendek supaya buat_tagihan tetap sukses bila gateway down
        with httpx.Client(timeout=8) as cli:
            r = cli.post(f"{GOPAY_GATEWAY_URL}/api/v1/qris", json=payload, headers=_gopay_headers())
            if r.status_code == 409:
                # amount bentrok dengan QRIS unik aktif lain: coba sekali tanpa unique code (fallback, QR statis)
                try:
                    payload2 = dict(payload)
                    payload2.pop("use_unique_code", None)
                    r = cli.post(f"{GOPAY_GATEWAY_URL}/api/v1/qris", json=payload2, headers=_gopay_headers())
                except Exception:
                    return None
        if r.status_code in (200, 201):
            j = r.json() if r.headers.get("content-type","").startswith("application/json") else {}
            # gateway azmi2409: {success:true, data:{qris_id,...}} atau {qris_id,...}
            d = j.get("data") if isinstance(j.get("data"), dict) else j
            # normalisasi key bila gateway alternatif
            qris_id = d.get("qris_id") or d.get("id") or d.get("qrisId")
            qr = d.get("qris_code") or d.get("qr_string") or d.get("qr") or d.get("data") or ""
            return {"qris_id": qris_id, "qr_string": qr,
                    "amount": d.get("amount"), "unique_code": d.get("unique_code", 0),
                    "base_amount": d.get("base_amount", int(amount)),
                    "expires_at": d.get("expires_at"), "qris_url": d.get("qris_url"),
                    "raw": d}
        # 4xx -> jangan retry, log ringan
        return None
    except Exception:
        return None


def qr_png_data_uri(payload: str) -> str:
    """Render payload QRIS jadi data-URI PNG di server (tanpa CDN/JS).
    Return '' bila payload kosong atau lib segno belum terpasang."""
    if not payload:
        return ""
    try:
        import segno
        import io
        import base64
        q = segno.make(str(payload).strip(), error="m")
        buf = io.BytesIO()
        q.save(buf, kind="png", scale=8, border=2, dark="#0F172A", light="#FFFFFF")
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return ""


def _info_qris_gateway(payload_eksternal, ref_eksternal: str = "") -> dict:
    """Ekstrak info QRIS gateway dari payload tersimpan: qr_string, nominal gateway, kode unik, expired, qris_id."""
    info = {"qr_string": "", "amount": None, "unique_code": 0, "base_amount": None,
            "expires_at": "", "qris_id": ref_eksternal or "", "qris_url": ""}
    try:
        if not payload_eksternal:
            return info
        import json as _js
        j = _js.loads(payload_eksternal) if isinstance(payload_eksternal, str) else (payload_eksternal or {})
        if not isinstance(j, dict):
            return info
        raw = j.get("raw") if isinstance(j.get("raw"), dict) else {}
        info["qr_string"] = (j.get("qr_string") or j.get("qris_code") or j.get("qr")
                             or raw.get("qr_string") or raw.get("qris_code") or "") or ""
        for k in ("amount", "unique_code", "base_amount", "expires_at", "qris_url", "qris_id"):
            v = j.get(k)
            if v is None and raw:
                v = raw.get(k)
            if v is not None and v != "":
                info[k] = v
        try:
            info["unique_code"] = int(info.get("unique_code") or 0)
        except Exception:
            info["unique_code"] = 0
        try:
            info["amount"] = int(info["amount"]) if info.get("amount") is not None else None
        except Exception:
            info["amount"] = None
        try:
            info["base_amount"] = int(info["base_amount"]) if info.get("base_amount") is not None else None
        except Exception:
            info["base_amount"] = None
    except Exception:
        pass
    return info


def _gateway_verify(amount: int, start_time_iso: str | None, qris_id: str | None = None) -> dict | None:
    """POST /api/v1/payments/verify {amount, startTime, trx_id} -> {paid, transaction}. None = error.
    trx_id=qris_id dipakai gateway sebagai scope claim agar tidak salah klaim antar QR se-nominal."""
    if not GOPAY_GATEWAY_URL or not GOPAY_API_KEY:
        return None
    try:
        payload = {"amount": int(amount)}
        if start_time_iso:
            payload["startTime"] = start_time_iso
            payload["start_time"] = start_time_iso
        if qris_id:
            payload["trx_id"] = qris_id
        with httpx.Client(timeout=10) as cli:
            r = cli.post(f"{GOPAY_GATEWAY_URL}/api/v1/payments/verify", json=payload, headers=_gopay_headers())
        if r.status_code == 200:
            j = r.json()
            # paid bisa di j["paid"] atau j["data"]["paid"]
            if isinstance(j.get("data"), dict) and "paid" in j["data"]:
                j = j["data"]
            return j
        return None
    except Exception:
        return None


def _aktivasi_pembayaran(pembayaran: dict, transaksi: dict | None = None, aktor: str = "gopay") -> bool:
    """Aktivasi langganan sama seperti admin verifikasi diterima. Idempoten: jika sudah diterima return True tanpa double.
    Returns True bila status akhir diterima (sudah/bjadi), False bila gagal."""
    pid = pembayaran.get("id")
    if not pid:
        return False
    with db() as c:
        row = c.execute("SELECT * FROM pembayaran WHERE id = ?", (pid,)).fetchone()
        if not row:
            return False
        p = dict(row)
        if p["status"] == "diterima":
            return True
        if p["status"] not in ("menunggu", "menunggu_verifikasi"):
            # ditolak atau lainnya — jangan auto-aktifkan
            return False
        # catat payload transaksi untuk audit
        payload = json.dumps(transaksi or {}, ensure_ascii=False) if transaksi else p.get("payload_eksternal")
        # jika sudah ada ref_eksternal berisi trx id, pertahankan bila transaksi baru tidak ada id
        ref = None
        if transaksi:
            ref = transaksi.get("transaction_id") or transaksi.get("transactionId") or transaksi.get("id") or transaksi.get("order_id") or transaksi.get("trx_id")
        ref = ref or p.get("ref_eksternal")
        upd = c.execute("UPDATE pembayaran SET status = 'diterima', diverifikasi_oleh = ?, catatan = ?, diputuskan_at = ?, ref_eksternal = COALESCE(?, ref_eksternal), payload_eksternal = COALESCE(?, payload_eksternal) WHERE id = ? AND status IN ('menunggu','menunggu_verifikasi')",
                  (aktor, json.dumps(transaksi or {}, ensure_ascii=False)[:1000] if transaksi else (p.get("catatan") or ""), now_iso(), ref, payload, pid))
        if not upd.rowcount:
            # sudah diaktivasi request bersamaan — idempoten, tanpa double
            return True
        lg = c.execute("SELECT * FROM langganan WHERE id = ?", (p.get("langganan_id"),)).fetchone()
        sekarang = datetime.now(timezone.utc)
        dasar = sekarang
        if lg and _dt(lg["berakhir_at"]) and _dt(lg["berakhir_at"]) > sekarang:
            dasar = _dt(lg["berakhir_at"])
        masa = 30
        if lg and lg["paket_id"]:
            pk = ambil_paket(paket_id=lg["paket_id"])
            masa = int((pk or {}).get("masa_langganan_hari") or 30)
        berakhir = (dasar + timedelta(days=masa)).isoformat()
        mulai = (lg["mulai_at"] if lg else now_iso())
        if lg and _dt(lg["berakhir_at"]) and _dt(lg["berakhir_at"]) <= sekarang:
            mulai = now_iso()
        if lg:
            c.execute("UPDATE langganan SET status = 'aktif', mulai_at = ?, berakhir_at = ?, dibayar_at = ?, diperbarui_at = ? WHERE id = ?",
                      (mulai, berakhir, now_iso(), now_iso(), p.get("langganan_id")))
            c.execute("UPDATE users SET langganan_expires_at = ?, paket_id = COALESCE(?, paket_id) WHERE id = ?",
                      (berakhir, lg["paket_id"], p["user_id"]))
        else:
            # tanpa langganan (edge) : tetap perpanjang users
            c.execute("UPDATE users SET langganan_expires_at = ? WHERE id = ?", (berakhir, p["user_id"]))
        langganan_id = p.get("langganan_id")
    audit(aktor, "pembayaran.aktivasi", f"pembayaran:{pid}", {"langganan_id": langganan_id, "transaksi": transaksi})
    # sinkron ke engine (sama seperti admin)
    try:
        with db() as cc:
            u = cc.execute("SELECT * FROM users WHERE id = ?", (pembayaran.get("user_id"),)).fetchone()
        if u:
            rekonsiliasi_masa_aktif(dict(u))
    except Exception:
        pass
    return True


def buat_tagihan(user, paket: dict, catatan: str = "pembelian paket") -> dict:
    """Buat langganan menunggu pembayaran + baris pembayaran dengan kode unik."""
    u = dict(user)
    sekarang = datetime.now(timezone.utc)
    masa = int(paket["masa_langganan_hari"] or 30)
    with db() as c:
        lg_lama = c.execute(
            "SELECT * FROM langganan WHERE user_id = ? AND status = 'aktif' ORDER BY id DESC LIMIT 1",
            (u["id"],),
        ).fetchone()
        dasar = sekarang
        if lg_lama:
            lama_berakhir = _dt(lg_lama["berakhir_at"])
            if lama_berakhir and lama_berakhir > sekarang:
                dasar = lama_berakhir
        mulai = sekarang.isoformat()
        berakhir = (dasar + timedelta(days=masa)).isoformat()
        cur = c.execute(
            "INSERT INTO langganan (user_id, paket_id, status, sumber, mulai_at, berakhir_at,"
            " nominal, mata_uang, catatan, dibuat_at, diperbarui_at)"
            " VALUES (?, ?, 'menunggu_pembayaran', 'manual', ?, ?, ?, 'IDR', ?, ?, ?)",
            (u["id"], paket["id"], mulai, berakhir, int(paket["harga_bulan"]), catatan, now_iso(), now_iso()),
        )
        lg_id = cur.lastrowid
        kode = kode_pembayaran_baru(c)
        cur = c.execute(
            "INSERT INTO pembayaran (langganan_id, user_id, metode, nominal, status, kode_pembayaran, dibuat_at)"
            " VALUES (?, ?, 'qris', ?, 'menunggu', ?, ?)",
            (lg_id, u["id"], int(paket["harga_bulan"]), kode, now_iso()),
        )
        bayar_id = cur.lastrowid
        # FULL-QRIS: buat QRIS di gateway, simpan qris_id + payload; fallback graceful bila down
        _qris = None
        try:
            _qris = buat_qris_gateway(int(paket["harga_bulan"]), kode, {"paket": paket.get("kode"), "langganan_id": lg_id})
        except Exception:
            _qris = None
        if _qris and (_qris.get("qris_id") or _qris.get("qr_string")):
            try:
                c.execute("UPDATE pembayaran SET ref_eksternal = ?, payload_eksternal = ? WHERE id = ?",
                          (_qris.get("qris_id") or "", json.dumps(_qris, ensure_ascii=False), bayar_id))
            except Exception:
                pass
    audit(u["username"], "langganan.dibuat", f"langganan:{lg_id}",
          {"paket": paket["kode"], "nominal": paket["harga_bulan"], "kode": kode})
    return {"langganan_id": lg_id, "pembayaran_id": bayar_id, "kode": kode, "berakhir_at": berakhir}


TEKS_STATUS_BAYAR = {
    "menunggu": "Menunggu pembayaran",
    "menunggu_verifikasi": "Menunggu verifikasi",
    "diterima": "Pembayaran diterima",
    "ditolak": "Pembayaran perlu diperbaiki",
}


def status_pembayaran_teks(p: dict) -> tuple[str, str]:
    """(teks badge, keterangan) yang tampil ke pengguna."""
    if p["status"] == "diterima":
        lg = None
        with db() as c:
            r = c.execute("SELECT * FROM langganan WHERE id = ?", (p.get("langganan_id"),)).fetchone()
            lg = dict(r) if r else None
        keterangan = (f"Langganan Anda sudah aktif sampai {tanggal_id((lg or {}).get('berakhir_at'))}."
                      if lg else "Pembayaran sudah kami terima.")
        return TEKS_STATUS_BAYAR["diterima"], keterangan
    if p["status"] == "ditolak":
        return TEKS_STATUS_BAYAR["ditolak"], "Bukti transfer tidak terbaca atau nominalnya tidak sesuai. Silakan unggah ulang."
    if p.get("bukti_path"):
        return TEKS_STATUS_BAYAR["menunggu_verifikasi"], "Bukti pembayaran sudah kami terima. Kami memverifikasi dalam 1x24 jam."
    return TEKS_STATUS_BAYAR["menunggu"], "Selesaikan pembayaran dan unggah buktinya."


# ---------------------------------------------------------------- onboarding wizard
LANGKAH_ONBOARDING = {
    1: {"judul": "Apa nama toko Anda?",
        "lede": "Nama ini yang dilihat pelanggan saat bot memperkenalkan diri.",
        "label": "Nama merchant", "placeholder": "Contoh: Kopi Sidajaya",
        "hint": "", "kolom": "nama_merchant"},
    2: {"judul": "Siapa yang menerima pesan yang tidak bisa dijawab bot?",
        "lede": "Komplain dan pertanyaan khusus akan diteruskan ke nomor ini, lengkap dengan isi chat-nya.",
        "label": "Nomor admin", "placeholder": "081234567890",
        "hint": "Gunakan nomor WhatsApp yang aktif di ponsel Anda. Contoh: 081234567890", "kolom": "nomor_admin"},
    3: {"judul": "Nomor WhatsApp apa yang dipakai bot untuk melayani pelanggan?",
        "lede": "Sediakan satu nomor WhatsApp khusus untuk bot. Nomor ini akan disambungkan pada langkah berikutnya.",
        "label": "Nomor bot", "placeholder": "081298765432",
        "hint": "Bisa nomor baru atau nomor yang sudah ada. Jangan pakai nomor admin, karena bot akan keluar dari WhatsApp di nomor itu.",
        "kolom": "nomor_bot"},
    4: {"judul": "Di mana daftar produk Anda?",
        "lede": "Bot membaca harga, stok, dan keterangan produk dari spreadsheet ini. Setiap kali Anda mengubah harga di sana, jawaban bot ikut berubah.",
        "label": "Link spreadsheet produk", "placeholder": "https://docs.google.com/spreadsheets/d/...",
        "hint": "Salin link Google Sheets dari tombol Bagikan, lalu tempel di sini. Tab harus bernama Produk dengan kolom: nama_produk, kode, kategori, harga, stok, satuan, deskripsi.",
        "kolom": "link_spreadsheet"},
}


@app.get("/mulai", response_class=HTMLResponse)
def mulai_page(request: Request, langkah: int = 0, info: str = ""):
    user, red = login_required(request)
    if red:
        return red
    u = dict(user)
    langkah = int(langkah or 0)
    if langkah < 1 or langkah > 4:
        langkah = min(4, int(u.get("onboarding_step") or 0) + 1)
    return templates.TemplateResponse(
        "mulai.html",
        {"request": request, "user": u, "langkah": langkah, "langkah_info": LANGKAH_ONBOARDING[langkah],
         "data": u, "info": info, "error": ""},
    )


@app.post("/mulai")
def mulai_simpan(request: Request, langkah: int = Form(...), nilai: str = Form(""), lewati: str = Form("")):
    user, red = login_required(request)
    if red:
        return red
    u = dict(user)
    langkah = max(1, min(4, int(langkah)))
    if lewati:
        if langkah == 1:
            return RedirectResponse("/mulai?langkah=1", status_code=303)
        with db() as c:
            c.execute("UPDATE users SET onboarding_step = MAX(COALESCE(onboarding_step,0), ?) WHERE id = ?",
                      (langkah, u["id"]))
        if langkah >= 4:
            return RedirectResponse("/dashboard?info=" + "Data toko bisa dilengkapi kapan saja dari menu dashboard.", status_code=303)
        return RedirectResponse(f"/mulai?langkah={langkah + 1}", status_code=303)

    nilai = (nilai or "").strip()
    galat = ""
    simpan = None
    if langkah == 1:
        if len(nilai) < 2:
            galat = "Nama merchant minimal 2 huruf."
        else:
            simpan = ("nama_merchant", nilai)
    elif langkah == 2:
        nomor = norm_phone(nilai)
        if not nomor:
            galat = "Nomor admin tidak valid (contoh: 081234567890)."
        else:
            simpan = ("nomor_admin", nomor)
    elif langkah == 3:
        nomor = norm_phone(nilai)
        if not nomor:
            galat = "Nomor bot tidak valid (contoh: 081234567890)."
        elif nomor == (u.get("nomor_admin") or ""):
            galat = "Nomor bot tidak boleh sama dengan nomor admin."
        else:
            simpan = ("nomor_bot", nomor)
    else:
        sid = sheet_id(nilai)
        if not sid:
            galat = "Harus URL Google Sheets atau ID spreadsheet."
        else:
            simpan = ("link_spreadsheet", sid)

    if galat or not simpan:
        return templates.TemplateResponse(
            request, "mulai.html",
            {"user": u, "langkah": langkah, "langkah_info": LANGKAH_ONBOARDING[langkah],
             "data": u, "info": "", "error": galat or "Periksa kembali isian yang ditandai merah."},
            status_code=400,
        )

    with db() as c:
        c.execute(f"UPDATE users SET {simpan[0]} = ?, onboarding_step = MAX(COALESCE(onboarding_step,0), ?) WHERE id = ?",
                  (simpan[1], langkah, u["id"]))
    audit(u["username"], "onboarding.simpan", f"user:{u['id']}", {"langkah": langkah, "kolom": simpan[0]})

    if langkah < 4:
        return RedirectResponse(f"/mulai?langkah={langkah + 1}&info=" + "Data tersimpan otomatis. Bisa dilanjutkan kapan saja.", status_code=303)

    # langkah 4 selesai: coba teruskan data ke sistem bot
    u2 = dict(current_user(request) or u)
    try:
        if u2.get("nomor_bot"):
            upsert_merchant(u2["nomor_bot"], u2.get("nama_merchant") or "", u2.get("nomor_admin") or "",
                            u2.get("link_spreadsheet") or "")
            with db() as c:
                c.execute("UPDATE users SET merchant_session = ? WHERE id = ?", (u2["nomor_bot"], u["id"]))
    except Exception:
        return RedirectResponse("/dashboard?error=" + "Data toko tersimpan di panel, tetapi belum terkirim ke sistem bot. Tekan Simpan data merchant di dashboard untuk mencoba lagi.", status_code=303)
    return RedirectResponse("/dashboard?info=" + "Data toko tersimpan. Sekarang sambungkan nomor bot ke WhatsApp.", status_code=303)


# ---------------------------------------------------------------- langganan
@app.get("/langganan", response_class=HTMLResponse)
def halaman_langganan(request: Request, info: str = ""):
    user, red = login_required(request)
    if red:
        return red
    u = dict(user)
    lg = langganan_aktif_terakhir(u["id"])
    paket_saya = ambil_paket(paket_id=(lg or {}).get("paket_id")) if (lg and lg["status"] == "aktif") else None
    with db() as c:
        tagihan = [dict(r) for r in c.execute(
            "SELECT * FROM pembayaran WHERE user_id = ? ORDER BY id DESC LIMIT 5", (u["id"],))]
    return templates.TemplateResponse(
        "langganan.html",
        {"request": request, "user": u,
        "paket_list": [dict(p, harga_tampil=rupiah(p["harga_bulan"]), kuota_tampil=ribuan(p["limit_pesan_bulan"]))
                    for p in daftar_paket(aktif_only=True)],
        "lg": dict(lg, berakhir_tanggal=tanggal_wib(lg.get("berakhir_at"))) if lg else None,
        "paket_saya": paket_saya, "kuota": info_kuota(u),
        "tagihan_terakhir": tagihan, "info": info},
    )


@app.post("/langganan/pilih")
def langganan_pilih(request: Request, paket_kode: str = Form(...)):
    user, red = login_required(request)
    if red:
        return red
    u = dict(user)
    paket = ambil_paket(kode=paket_kode.strip().lower())
    if not paket or not paket["aktif"]:
        return RedirectResponse("/langganan?info=" + "Paket tidak ditemukan. Silakan pilih paket lain.", status_code=303)
    tagihan = buat_tagihan(u, paket, "pembelian paket " + paket["nama"])
    return RedirectResponse(f"/langganan/bayar?kode={tagihan['kode']}", status_code=303)


@app.get("/langganan/bayar", response_class=HTMLResponse)
def halaman_bayar(request: Request, kode: str = "", info: str = "", error: str = ""):
    user, red = login_required(request)
    if red:
        return red
    u = dict(user)
    with db() as c:
        if kode:
            p = c.execute("SELECT * FROM pembayaran WHERE kode_pembayaran = ? AND user_id = ?", (kode, u["id"])).fetchone()
        else:
            p = c.execute("SELECT * FROM pembayaran WHERE user_id = ? ORDER BY id DESC LIMIT 1", (u["id"],)).fetchone()
    if not p:
        return RedirectResponse("/langganan?info=" + "Kode pembayaran tidak ditemukan. Buka kembali dari menu Langganan.", status_code=303)
    p = dict(p)
    lg = None
    paket = None
    with db() as c:
        r = c.execute("SELECT * FROM langganan WHERE id = ?", (p.get("langganan_id"),)).fetchone()
        lg = dict(r) if r else None
    if lg:
        paket = ambil_paket(paket_id=lg.get("paket_id"))
    s = get_settings()
    badge, keterangan = status_pembayaran_teks(p)
    # QR payload for bayar.html — nominal & kode unik diambil dari gateway (bukan harga katalog)
    qris = _info_qris_gateway(p.get("payload_eksternal"), p.get("ref_eksternal") or "")
    qr_payload = qris["qr_string"]
    # qris_url gateway menunjuk host Docker internal (tak bisa dibuka browser) ->
    # render PNG di server jadi data-URI (tak bergantung CDN/JS); canvas jadi cadangan
    qr_image_url = qr_png_data_uri(qr_payload)
    nominal_qris = qris["amount"] if qris["amount"] else int(p["nominal"])
    if not qr_payload:
        _ref = p.get("ref_eksternal") or ""
        if len(_ref) >= 20:
            qr_payload = _ref
    return templates.TemplateResponse(
        "bayar.html",
        {"request": request, "user": u, "p": p, "lg": lg, "paket": paket, "s": s,
         "badge": badge, "keterangan": keterangan, "info": info, "error": error,
         "harga_tampil": rupiah(nominal_qris), "kode": p["kode_pembayaran"],
         "qr_payload": qr_payload, "qr_image_url": qr_image_url,
         "nominal_qris": nominal_qris, "kode_unik": qris["unique_code"],
         "nominal_dasar": qris["base_amount"] if qris["base_amount"] else int(p["nominal"]),
         "kedaluwarsa": qris["expires_at"], "qris_id": qris["qris_id"]},
    )


@app.post("/langganan/bayar/bukti")
def unggah_bukti(request: Request, pembayaran_id: int = Form(...), file: UploadFile = File(...)):
    user, red = login_required(request)
    if red:
        return red
    u = dict(user)
    with db() as c:
        r = c.execute("SELECT * FROM pembayaran WHERE id = ? AND user_id = ?", (pembayaran_id, u["id"])).fetchone()
    if not r:
        return RedirectResponse("/langganan/riwayat?error=" + "Kode pembayaran tidak ditemukan. Buka kembali dari menu Langganan.", status_code=303)
    p = dict(r)
    kode = p["kode_pembayaran"]
    if p["status"] == "diterima":
        return RedirectResponse(f"/langganan/bayar?kode={kode}&info=" + f"Pembayaran untuk kode {kode} sudah diterima.", status_code=303)
    if p["status"] == "menunggu" and p.get("bukti_path"):
        return RedirectResponse(f"/langganan/bayar?kode={kode}&error=" + f"Bukti untuk kode pembayaran {kode} sudah kami terima dan sedang diverifikasi.", status_code=303)

    isi = file.file.read(MAKS_UNGGAH + 1)
    nama = (file.filename or "").lower()
    ekstensi = ".jpg" if nama.endswith((".jpg", ".jpeg")) else (".png" if nama.endswith(".png") else "")
    if not ekstensi or len(isi) > MAKS_UNGGAH or not isi:
        return RedirectResponse(f"/langganan/bayar?kode={kode}&error=" + "Berkas harus berformat JPG atau PNG dan tidak lebih dari 5 MB.", status_code=303)
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    path = os.path.join(UPLOAD_DIR, f"{p['id']}{ekstensi}")
    with open(path, "wb") as f:
        f.write(isi)
    with db() as c:
        c.execute("UPDATE pembayaran SET bukti_path = ?, status = 'menunggu', catatan = NULL WHERE id = ?", (path, p["id"]))
    audit(u["username"], "pembayaran.bukti", f"pembayaran:{p['id']}", {"kode": kode})
    return RedirectResponse(f"/langganan/bayar?kode={kode}&info=" + "Bukti pembayaran terkirim. Kami memverifikasi dalam 1x24 jam.", status_code=303)


@app.get("/langganan/bayar/status")
def langganan_bayar_status(request: Request, kode: str = ""):
    """Polling verifikasi: cek gateway POST /api/v1/payments/verify {amount, startTime}."""
    user, red = login_required(request)
    if red:
        return JSONResponse({"ok": False, "error": "Unauthorized"}, 401)
    u = dict(user)
    kode = (kode or "").strip()
    if not kode:
        return JSONResponse({"ok": False, "error": "kode wajib"}, 400)
    with db() as c:
        r = c.execute("SELECT * FROM pembayaran WHERE kode_pembayaran = ? AND user_id = ?", (kode, u["id"])).fetchone()
    if not r:
        return JSONResponse({"ok": False, "error": "kode tidak ditemukan"}, 404)
    p = dict(r)
    if p["status"] == "diterima":
        lg = None
        with db() as c:
            rr = c.execute("SELECT * FROM langganan WHERE id = ?", (p.get("langganan_id"),)).fetchone()
            lg = dict(rr) if rr else None
        return JSONResponse({"ok": True, "paid": True, "status": "diterima", "kode": kode, "berakhir_at": (lg or {}).get("berakhir_at")})
    # belum diterima: tanya gateway — pakai nominal QRIS gateway + scope qris_id agar tak salah klaim
    qris = _info_qris_gateway(p.get("payload_eksternal"), p.get("ref_eksternal") or "")
    nominal_verify = qris["amount"] if qris["amount"] else int(p["nominal"])
    # QR gateway hanya hidup 5 menit
    try:
        exp_dt = _dt(qris.get("expires_at")) if qris.get("expires_at") else None
        if exp_dt and exp_dt.tzinfo is None:
            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        if exp_dt and exp_dt < datetime.now(timezone.utc):
            return JSONResponse({"ok": True, "paid": False, "status": "kedaluwarsa", "kode": kode})
    except Exception:
        pass
    j = _gateway_verify(nominal_verify, p.get("dibuat_at"), qris["qris_id"] or None)
    paid = bool(j and (j.get("paid") is True or j.get("success") is True and j.get("paid") is not False and j.get("transaction")))
    # kompat: gateway bisa balikin {paid:false, transaction:null} atau {paid:true, transaction:{...}}
    if j is not None:
        # jika response jelas paid:false -> belum bayar
        if j.get("paid") is False:
            paid = False
        elif j.get("paid") is True:
            paid = True
        elif j.get("transaction"):
            paid = True
    if paid:
        trx = (j.get("transaction") if isinstance(j, dict) else None) or {}
        _aktivasi_pembayaran(p, trx, aktor="gopay.verify")
        # ambil status terbaru
        with db() as c:
            r2 = c.execute("SELECT * FROM pembayaran WHERE id = ?", (p["id"],)).fetchone()
            p2 = dict(r2) if r2 else p
            lg = c.execute("SELECT * FROM langganan WHERE id = ?", (p.get("langganan_id"),)).fetchone()
            lg = dict(lg) if lg else None
        return JSONResponse({"ok": True, "paid": True, "status": p2.get("status"), "kode": kode, "berakhir_at": (lg or {}).get("berakhir_at"), "transaction": trx})
    return JSONResponse({"ok": True, "paid": False, "status": p.get("status"), "kode": kode})



# ---------------------------------------------------------------- PAYG topup
@app.get("/payg/topup", response_class=HTMLResponse)
def payg_topup_page(request: Request):
    user, red = login_required(request)
    if red:
        return red
    u = dict(user)
    kuota = info_kuota(u)
    html = f"""<!DOCTYPE html><html lang="id"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Topup PAYG — CSku</title>
<style>
:root{{--bg:#0F172A;--card:#1E293B;--card2:#0F172A;--border:#334155;--fg:#F8FAFC;--muted:#94A3B8;--accent:#22C55E;--radius:12px}}
*{{box-sizing:border-box}}body{{margin:0;font-family:system-ui,sans-serif;background:var(--bg);color:var(--fg);padding:24px}}
.card{{background:var(--card);border:1px solid var(--border);border-radius:var(--radius);padding:22px;max-width:560px;margin:0 auto}}
h1{{margin:0 0 6px;font-size:20px}} .hint{{color:var(--muted);font-size:13px;line-height:1.5}}
.preset{{display:flex;gap:8px;flex-wrap:wrap;margin:14px 0}}
.preset button{{padding:10px 14px;border-radius:999px;border:1px solid var(--border);background:var(--card2);color:var(--fg);cursor:pointer;font-weight:600}}
.preset button.active{{background:var(--accent);color:#0F172A;border-color:var(--accent)}}
.input{{width:100%;padding:12px;border-radius:10px;border:1px solid var(--border);background:var(--card2);color:var(--fg);font-size:16px}}
.btn{{padding:11px 16px;border-radius:10px;border:1px solid var(--border);cursor:pointer;font-weight:700}} .btn-primary{{background:var(--accent);color:#0F172A;border-color:var(--accent)}}
.kv{{display:flex;justify-content:space-between;padding:8px 0;border-bottom:1px solid #1e293b;font-size:13px}} .kv span:last-child{{color:var(--muted)}}
</style></head><body>
<div class="card">
  <a href="/dashboard" style="color:var(--accent);font-size:13px">← Dashboard</a>
  <h1 style="margin-top:10px">Topup PAYG</h1>
  <p class="hint">Isi saldo PAYG untuk balasan melebihi kuota. 1 balasan = {kuota['tarif_payg']} rupiah (estimasi {kuota['estimasi_payg']} balasan dari saldo {kuota['payg_saldo_tampil']}). Minimal Rp2.000.</p>
  <div class="kv"><span>Saldo PAYG sekarang</span><span>{kuota['payg_saldo_tampil']}</span></div>
  <div class="kv"><span>Tarif per balasan</span><span>Rp{kuota['tarif_payg']:,}</span></div>
  <div class="kv"><span>Estimasi balasan</span><span>{kuota['estimasi_payg']} balasan</span></div>
  <div class="preset" id="preset">
    <button type="button" data-v="2000">Rp2.000</button>
    <button type="button" data-v="5000">Rp5.000</button>
    <button type="button" data-v="10000">Rp10.000</button>
    <button type="button" data-v="30000">Rp30.000</button>
  </div>
  <label class="hint" for="nominal">Nominal topup (Rp)</label>
  <input id="nominal" class="input" type="number" min="2000" step="500" placeholder="2000" value="2000">
  <div id="msg" class="hint" style="margin-top:8px;color:#f87171" hidden></div>
  <div style="display:flex;gap:10px;margin-top:14px">
    <button id="btn-buat" class="btn btn-primary" type="button" style="flex:1">Buat QRIS</button>
    <a class="btn" href="/langganan/riwayat" style="text-align:center;text-decoration:none;color:var(--fg);display:grid;place-items:center">Riwayat</a>
  </div>
  
  <div id="qr-area" hidden style="margin-top:16px;padding:16px;background:#fff;border-radius:12px;color:#0F172A;text-align:center">
    <div id="qr-code"></div>
    <div style="margin-top:8px;font-size:13px"><b id="qr-kode"></b> — <span id="qr-nominal"></span></div>
    <a id="qr-link" href="#" style="display:inline-block;margin-top:8px;color:#047857">Buka halaman bayar →</a>
  </div>
</div>
<script>
(function(){{
  var inp=document.getElementById('nominal'), msg=document.getElementById('msg');
  document.querySelectorAll('#preset button').forEach(function(b){{
    b.addEventListener('click', function(){{
      document.querySelectorAll('#preset button').forEach(function(x){{x.classList.remove('active')}});
      b.classList.add('active');
      inp.value=b.getAttribute('data-v');
    }});
  }});
  document.getElementById('btn-buat').addEventListener('click', async function(){{
    var v=parseInt(inp.value||0,10);
    msg.hidden=true;
    if(!v || v<2000){{ msg.textContent='Minimal Rp2.000'; msg.hidden=false; return; }}
    var btn=this; btn.disabled=true; btn.textContent='Membuat...';
    try{{
      var r=await fetch('/payg/topup/buat', {{method:'POST', headers:{{'Content-Type':'application/json'}}, body: JSON.stringify({{nominal:v}})}});
      var j=await r.json();
      if(!r.ok || !j.ok) throw new Error(j.error||'Gagal');
      window.location.href='/payg/bayar?kode='+encodeURIComponent(j.kode);
    }}catch(e){{ msg.textContent=e.message||'Gagal membuat QRIS'; msg.hidden=false; }}
    finally{{ btn.disabled=false; btn.textContent='Buat QRIS'; }}
  }});
}})();
</script>
</body></html>"""
    return HTMLResponse(html)

@app.post("/payg/topup/buat")
async def payg_topup_buat(request: Request):
    user, red = login_required(request)
    if red:
        return JSONResponse({"ok": False, "error": "Unauthorized"}, 401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        nominal = int(str(body.get("nominal") or "").replace(".", "").replace(",", "").strip() or 0)
    except Exception:
        nominal = 0
    if nominal < 2000:
        return JSONResponse({"ok": False, "error": "Minimal topup Rp2.000"}, 400)
    if nominal > 10000000:
        return JSONResponse({"ok": False, "error": "Maksimal Rp10.000.000"}, 400)
    u = dict(user)
    import time as _t
    _now = _t.time()
    _lst = _payg_buat_rl.get(u["id"], [])
    _lst = [x for x in _lst if _now - x < 3600]
    if sum(1 for x in _lst if _now - x < 60) >= 3:
        return JSONResponse({"ok": False, "error":"Terlalu sering, coba lagi 1 menit"}, 429)
    if len(_lst) >= 10:
        return JSONResponse({"ok": False, "error":"Batas 10 topup/jam"}, 429)
    _ensure_payg_schema()
    with db() as c:
        kode = _kode_payg_baru(c)
        cur = c.execute("INSERT INTO payg_topup (user_id, kode, kode_pembayaran, nominal, status, dibuat_at) VALUES (?, ?, ?, ?, 'menunggu', ?)", (u["id"], kode, kode, nominal, now_iso()))
        payg_id = cur.lastrowid
    # buat QRIS gateway (fallback tetap ok bila down)
    qris = None
    try:
        qris = buat_qris_gateway(int(nominal), kode, {"payg": True, "user_id": u["id"]})
    except Exception:
        qris = None
    if qris and (qris.get("qris_id") or qris.get("qr_string")):
        try:
            with db() as c:
                c.execute("UPDATE payg_topup SET ref_eksternal = ?, payload_eksternal = ? WHERE id = ?", (qris.get("qris_id") or "", json.dumps(qris, ensure_ascii=False), payg_id))
        except Exception:
            pass
    _lst.append(_now); _payg_buat_rl[u["id"]] = _lst
    audit(u["username"], "payg.topup_buat", f"payg:{kode}", {"nominal": nominal, "qris_id": (qris or {}).get("qris_id")})
    return JSONResponse({"ok": True, "kode": kode, "nominal": nominal, "qris_id": (qris or {}).get("qris_id"), "qr_string": (qris or {}).get("qr_string") or (qris or {}).get("raw", {}).get("qr_string") if isinstance(qris, dict) else None, "qris": qris})

@app.get("/payg/bayar", response_class=HTMLResponse)
def payg_bayar(request: Request, kode: str = ""):
    user, red = login_required(request)
    if red:
        return red
    u = dict(user)
    kode = (kode or "").strip()
    if not kode:
        return RedirectResponse("/payg/topup", status_code=303)
    _ensure_payg_schema()
    with db() as c:
        r = c.execute("SELECT * FROM payg_topup WHERE kode = ? AND user_id = ?", (kode, u["id"])).fetchone()
        # admin boleh lihat kode orang lain
        if not r and u.get("is_admin"):
            r = c.execute("SELECT * FROM payg_topup WHERE kode = ?", (kode,)).fetchone()
    if not r:
        return RedirectResponse("/payg/topup?error=kode tidak ditemukan", status_code=303)
    p = dict(r)
    s = get_settings()
    # info QRIS dari gateway: nominal akhir (termasuk kode unik), bukan nominal mentah user
    qris = _info_qris_gateway(p.get("payload_eksternal"), p.get("ref_eksternal") or "")
    qr_payload = qris["qr_string"]
    # qris_url gateway menunjuk host Docker internal (tak bisa dibuka browser) ->
    # render PNG di server jadi data-URI (tak bergantung CDN/JS); canvas jadi cadangan
    qr_image_url = qr_png_data_uri(qr_payload)
    # if still empty, try ref as payload
    if not qr_payload:
        qr_payload = p.get("ref_eksternal") or ""
        # ref is qris_id not payload -> keep empty, template will show placeholder
        if len(qr_payload) < 20:
            qr_payload = ""
    nominal_qris = qris["amount"] if qris["amount"] else int(p["nominal"])
    nominal_pokok = int(p["nominal"])
    badge = "Pembayaran diterima" if p["status"]=="diterima" else ("Menunggu pembayaran" if p["status"]=="menunggu" else p["status"])
    keterangan = "Saldo PAYG akan masuk otomatis setelah QRIS dibayar." if p["status"]=="menunggu" else ("Saldo PAYG sudah masuk." if p["status"]=="diterima" else "Topup perlu diperiksa.")
    kuota = info_kuota(u)
    tarif = int(kuota.get("tarif_payg") or 500)
    # estimasi dari POKOK saja (kode unik hanya untuk konfirmasi, bukan saldo)
    estimasi = nominal_pokok // tarif if tarif else 0
    return templates.TemplateResponse(
        "payg_bayar.html",
        {"request": request, "user": u, "p": p, "s": s,
         "badge": badge, "keterangan": keterangan, "info": "", "error": "",
         "harga_tampil": rupiah(nominal_qris), "nominal_tampil": rupiah(nominal_qris),
         "kode": p["kode"], "nominal_qris": nominal_qris, "kode_unik": qris["unique_code"],
         "nominal_dasar": qris["base_amount"] if qris["base_amount"] else int(p["nominal"]),
         "qr_payload": qr_payload, "qr_image_url": qr_image_url,
         "kedaluwarsa": qris["expires_at"], "qris_id": qris["qris_id"],
         "payg_estimasi": estimasi, "payg_tarif": tarif},
    )

@app.get("/payg/status")
def payg_status(request: Request, kode: str = ""):
    user, red = login_required(request)
    if red:
        return JSONResponse({"ok": False, "error": "Unauthorized"}, 401)
    kode = (kode or "").strip()
    if not kode:
        return JSONResponse({"ok": False, "error": "kode wajib"}, 400)
    _ensure_payg_schema()
    with db() as c:
        r = c.execute("SELECT * FROM payg_topup WHERE kode = ? AND user_id = ?", (kode, dict(user)["id"])).fetchone()
        if not r and dict(user).get("is_admin"):
            r = c.execute("SELECT * FROM payg_topup WHERE kode = ?", (kode,)).fetchone()
    if not r:
        return JSONResponse({"ok": False, "error": "kode tidak ditemukan"}, 404)
    p = dict(r)
    qris = _info_qris_gateway(p.get("payload_eksternal"), p.get("ref_eksternal") or "")
    nominal_verify = qris["amount"] if qris["amount"] else int(p["nominal"])
    if p["status"] == "diterima":
        return JSONResponse({"ok": True, "paid": True, "status": "diterima", "kode": kode, "nominal": nominal_verify})
    # QR gateway hanya hidup 5 menit: tandai kedaluwarsa agar frontend berhenti polling & user buat tagihan baru
    try:
        exp_dt = _dt(qris.get("expires_at")) if qris.get("expires_at") else None
        if exp_dt and exp_dt.tzinfo is None:
            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        if exp_dt and exp_dt < datetime.now(timezone.utc):
            return JSONResponse({"ok": True, "paid": False, "status": "kedaluwarsa", "kode": kode, "nominal": nominal_verify})
    except Exception:
        pass
    # tanya gateway — nominal QRIS gateway + scope qris_id
    j = _gateway_verify(nominal_verify, p.get("dibuat_at"), qris["qris_id"] or None)
    paid = False
    if j is not None:
        if j.get("paid") is True:
            paid = True
        elif j.get("paid") is False:
            paid = False
        elif j.get("transaction"):
            paid = True
    if paid:
        trx = (j.get("transaction") if isinstance(j, dict) else None) or {}
        _topup = None
        _pull_uid = None
        with db() as c:
            cur = c.execute("SELECT id, status, nominal, user_id FROM payg_topup WHERE kode = ?", (kode,)).fetchone()
            if cur and cur["status"] != "diterima":
                row_u = c.execute("SELECT merchant_session, nomor_bot FROM users WHERE id = ?", (cur["user_id"],)).fetchone()
                sesi = (row_u["merchant_session"] or row_u["nomor_bot"] or "") if row_u else ""
                _topup = (int(cur["user_id"]), sesi, int(cur["nominal"]), str(kode), json.dumps(trx, ensure_ascii=False))
            elif cur:
                _pull_uid = int(cur["user_id"])
        saldo_baru = _selesaikan_topup_payg(*_topup) if _topup else None
        if _topup and saldo_baru is None:
            return JSONResponse({"ok": False, "error": "Saldo belum tersinkron; pembayaran akan dicoba ulang."}, 503)
        if _topup:
            audit("gopay.verify", "payg.aktivasi", f"payg:{kode}", {"nominal": _topup[2], "saldo_baru": saldo_baru, "transaction": trx})
        elif _pull_uid:
            _sinkron_payg_dari_pg(_pull_uid)
        return JSONResponse({"ok": True, "paid": True, "status": "diterima", "kode": kode, "transaction": trx})
    return JSONResponse({"ok": True, "paid": False, "status": p.get("status"), "kode": kode})

@app.post("/webhook/gopay")
async def webhook_gopay(request: Request):
    """Webhook gateway: payment.success {transaction:{amount,transaction_id}} atau {data:{amount}}.
    Harus idempoten dan merespon 200 untuk webhook.ping."""
    try:
        body = await request.body()
        text_body = body.decode("utf-8", errors="ignore") if body else ""
        try:
            payload = json.loads(text_body) if text_body else {}
        except Exception:
            payload = {}
        # === HMAC verify (gateway WEBHOOK_SECRET_KEY -> X-Webhook-Signature: sha256=hex) ===
        # KRITIS: tanpa bypass localhost/forward — semua request wajib signature valid.
        sig = request.headers.get("x-webhook-signature") or request.headers.get("X-Webhook-Signature") or ""
        if not GOPAY_WEBHOOK_SECRET or not text_body:
            return JSONResponse({"ok": False, "error": "webhook secret belum dikonfigurasi"}, 500)
        expected = "sha256=" + __import__("hmac").new(GOPAY_WEBHOOK_SECRET.encode(), text_body.encode(), __import__("hashlib").sha256).hexdigest()
        import hmac as _hmac
        ok = _hmac.compare_digest(expected, sig) or _hmac.compare_digest(expected.replace("sha256=", ""), sig) if sig else False
        if not ok:
            return JSONResponse({"ok": False, "error": "invalid signature"}, status_code=401)
        # ping: harus 200 apapun — payload event webhook.ping
        event = (payload.get("event") or payload.get("type") or "").lower()
        if event in ("webhook.ping", "ping", "webhook_ping") or payload.get("data", {}).get("message") == "Webhook verification ping" or "ping" in str(payload.get("event","")).lower():
            return JSONResponse({"ok": True, "pong": True})
        # kadang gateway kirim {event:"webhook.ping", data:{...}} tanpa type
        if event == "webhook.ping":
            return JSONResponse({"ok": True, "pong": True})
        # heuristik ping tanpa event: body berisi ping
        if text_body and "webhook.ping" in text_body and not payload.get("data", {}).get("transaction"):
            # cek signature sudah lewat? tetap 200
            return JSONResponse({"ok": True, "pong": True})

        # parsing amount dari berbagai bentuk
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        trx = None
        # gateway dispatchWebhookEvent("payment.success", {transaction: matched, qris_id})
        # jadi payload = {event:"payment.success", data:{transaction:{...}, qris_id:...}}
        if isinstance(data.get("transaction"), dict):
            trx = data["transaction"]
        elif isinstance(payload.get("transaction"), dict):
            trx = payload["transaction"]
        elif isinstance(data, dict) and data.get("amount"):
            trx = data
        elif isinstance(payload, dict) and payload.get("amount"):
            trx = payload

        # fallback: cari amount di berbagai tempat
        amount = None
        for src in (trx or {}, data or {}, payload or {}):
            for k in ("amount", "nominal", "gross_amount", "total", "value"):
                if src.get(k) is not None:
                    try:
                        amount = int(str(src.get(k)).replace(".","").replace(",",""))
                        break
                    except Exception:
                        pass
            if amount:
                break
        # jika tidak ada amount sama sekali tapi bukan ping -> tetap 200 tapi tidak aktivasi (hindari 500 -> retry flood)
        if not amount:
            # masih cek: bila payload mengandung qris_id/reference -> coba aktivasi via reference
            ref = (data.get("qris_id") or data.get("reference") or payload.get("reference") or payload.get("qris_id") or "") if isinstance(data, dict) else ""
            if ref:
                with db() as c:
                    # cari pembayaran pending dengan kode = reference atau ref_eksternal = qris_id
                    r = c.execute("SELECT * FROM pembayaran WHERE (kode_pembayaran = ? OR ref_eksternal = ?) AND status IN ('menunggu','menunggu_verifikasi') LIMIT 1", (str(ref), str(ref))).fetchone()
                    if r:
                        _aktivasi_pembayaran(dict(r), trx or data or payload, aktor="gopay.webhook")
            return JSONResponse({"ok": True, "received": True})

        # PAYG: reference/qris_id exact DULU (otoritatif), baru nominal gateway.
        # Nominal yang dicocokkan = nominal QRIS gateway tersimpan (termasuk kode unik), bukan nominal mentah.
        try:
            _ensure_payg_schema()
            ref_payg = (data.get("qris_id") or data.get("reference") or payload.get("reference") or payload.get("qris_id") or payload.get("qrisId") or "") if isinstance(data, dict) else ""
            if ref_payg:
                _topup_ref = None
                _d = None
                _fresh = None
                with db() as _c_ref:
                    _r = _c_ref.execute("SELECT * FROM payg_topup WHERE (kode = ? OR kode_pembayaran = ? OR ref_eksternal = ?) AND status IN ('menunggu','menunggu_verifikasi') LIMIT 1", (str(ref_payg), str(ref_payg), str(ref_payg))).fetchone()
                    if _r:
                        _d = dict(_r)
                        _fresh = _c_ref.execute("SELECT status, nominal, user_id FROM payg_topup WHERE id = ?", (_d["id"],)).fetchone()
                        if _fresh and _fresh["status"] in ("menunggu","menunggu_verifikasi"):
                            _ru = _c_ref.execute("SELECT merchant_session, nomor_bot FROM users WHERE id = ?", (_fresh["user_id"],)).fetchone()
                            _sesi_ref = ((_ru["merchant_session"] or _ru["nomor_bot"] or "") if _ru else "")
                            _topup_ref = (int(_fresh["user_id"]), _sesi_ref, int(_fresh["nominal"]),
                                          str(_d.get("kode") or _d.get("kode_pembayaran")),
                                          json.dumps(trx or data or payload, ensure_ascii=False))
                if _d:
                    _saldo_baru = _selesaikan_topup_payg(*_topup_ref) if _topup_ref else None
                    if _topup_ref and _saldo_baru is None:
                        return JSONResponse({"ok": False, "error": "Saldo belum tersinkron; webhook dapat dicoba ulang."}, 503)
                    if _topup_ref:
                        audit("gopay.webhook", "payg.aktivasi", f"payg:{_d.get('kode')}", {"ref": ref_payg, "nominal": _fresh["nominal"], "saldo_baru": _saldo_baru, "transaction": trx or data or payload})
                    return JSONResponse({"ok": True, "activated": True, "kode": _d.get("kode"), "payg": True, "via":"ref"})
            payg_cands = []
            with db() as _cpg:
                _rows_pg = _cpg.execute("SELECT * FROM payg_topup WHERE status IN ('menunggu','menunggu_verifikasi') ORDER BY id DESC LIMIT 50").fetchall()
                for _r in _rows_pg:
                    _d = dict(_r)
                    _exp = (_info_qris_gateway(_d.get("payload_eksternal"), _d.get("ref_eksternal") or "")["amount"]
                            or int(_d.get("nominal") or 0))
                    if amount != _exp:
                        continue
                    # tanpa reference: hanya klaim bila 1 kandidat ATAU termuda < 10 mnt (anti salah-klaim nominal kecil sama)
                    try:
                        _umur = (datetime.now(timezone.utc) - _dt(_d.get("dibuat_at"))).total_seconds() if _dt(_d.get("dibuat_at")) else 1e9
                    except Exception:
                        _umur = 1e9
                    _d["_umur_detik"] = _umur
                    payg_cands.append(_d)
            if payg_cands:
                # pilih paling baru; tolak bila kandidat >1 dan semuanya tua (>10 mnt) — tunggu reference/webhook resmi
                _tgt = payg_cands[0]
                if len(payg_cands) > 1 and all((_x.get("_umur_detik") or 1e9) > 600 for _x in payg_cands):
                    return JSONResponse({"ok": True, "no_match": True, "amount": amount, "alasan": "banyak kandidat tua tanpa reference"})
                _topup_nominal = None
                _fresh_nominal = None
                with db() as _cc:
                    _fresh = _cc.execute("SELECT status, nominal, user_id FROM payg_topup WHERE id = ?", (_tgt["id"],)).fetchone()
                    if _fresh and _fresh["status"] == "diterima":
                        return JSONResponse({"ok": True, "already_paid": True, "kode": _tgt.get("kode"), "payg": True})
                    if _fresh and _fresh["status"] in ("menunggu","menunggu_verifikasi"):
                        _ru = _cc.execute("SELECT merchant_session, nomor_bot FROM users WHERE id = ?", (_fresh["user_id"],)).fetchone()
                        _sesi_nominal = ((_ru["merchant_session"] or _ru["nomor_bot"] or "") if _ru else "")
                        _topup_nominal = (int(_fresh["user_id"]), _sesi_nominal, int(_fresh["nominal"]),
                                          str(_tgt.get("kode") or _tgt.get("kode_pembayaran")),
                                          json.dumps(trx or data or payload, ensure_ascii=False))
                        _fresh_nominal = int(_fresh["nominal"])
                if _topup_nominal:
                    _saldo2 = _selesaikan_topup_payg(*_topup_nominal)
                    if _saldo2 is None:
                        return JSONResponse({"ok": False, "error": "Saldo belum tersinkron; webhook dapat dicoba ulang."}, 503)
                    audit("gopay.webhook", "payg.aktivasi", f"payg:{_tgt.get('kode')}", {"via": "nominal", "amount": amount, "nominal": _fresh_nominal, "saldo_baru": _saldo2, "transaction": trx or data or payload})
                return JSONResponse({"ok": True, "activated": True, "kode": _tgt.get("kode"), "payg": True})
            # idempoten: cek payg sudah diterima dengan nominal gateway yang sama
            with db() as _cpg2:
                _rows_done = _cpg2.execute("SELECT * FROM payg_topup WHERE status='diterima' ORDER BY id DESC LIMIT 50").fetchall()
                for _r in _rows_done:
                    _d = dict(_r)
                    _exp = (_info_qris_gateway(_d.get("payload_eksternal"), _d.get("ref_eksternal") or "")["amount"]
                            or int(_d.get("nominal") or 0))
                    if amount == _exp:
                        return JSONResponse({"ok": True, "already_paid": True, "kode": _d.get("kode"), "payg": True})
        except Exception as _e_payg:
            pass
        # cari pembayaran pending — nominal yang dicocokkan = nominal QRIS gateway (termasuk kode unik)
        # Toleransi: amount bisa dalam sen (x100) — samakan dengan paymentService match
        # reference exact (qris_id / kode) before amount-only
        ref2 = (data.get("qris_id") or data.get("reference") or payload.get("reference") or payload.get("qris_id") or "") if isinstance(data, dict) else ""
        if ref2:
            with db() as c:
                r = c.execute("SELECT * FROM pembayaran WHERE (kode_pembayaran = ? OR ref_eksternal = ?) AND status IN ('menunggu','menunggu_verifikasi') LIMIT 1", (str(ref2), str(ref2))).fetchone()
                if r:
                    d = dict(r)
                    _aktivasi_pembayaran(d, trx or data or payload, aktor="gopay.webhook")
                    return JSONResponse({"ok": True, "activated": True, "kode": d.get("kode_pembayaran"), "via":"ref"})

        def _cocok_nominal(amount_wh: int, row_nominal: int, payload_eksternal=None, ref_eksternal: str = "") -> bool:
            # KRITIS: exact nominal gateway saja — tanpa toleransi sen x100 / //100.
            exp = (_info_qris_gateway(payload_eksternal, ref_eksternal or "")["amount"]
                   or int(row_nominal or 0))
            return amount_wh == exp

        candidates = []
        with db() as c:
            rows = c.execute("SELECT * FROM pembayaran WHERE status IN ('menunggu','menunggu_verifikasi') ORDER BY id DESC LIMIT 50").fetchall()
            for r in rows:
                d = dict(r)
                # cocok bila amount == nom gateway atau amount == nom*100 atau round(amount/100)==nom
                if _cocok_nominal(amount, int(d.get("nominal") or 0), d.get("payload_eksternal"), d.get("ref_eksternal") or ""):
                    candidates.append(d)
        # jika tidak ketemu via pending, cek juga bila amount matching tapi sudah diterima (idempoten)
        if not candidates:
            with db() as c:
                rows = c.execute("SELECT * FROM pembayaran WHERE status = 'diterima' ORDER BY id DESC LIMIT 50").fetchall()
                for r in rows:
                    d = dict(r)
                    if _cocok_nominal(amount, int(d.get("nominal") or 0), d.get("payload_eksternal"), d.get("ref_eksternal") or ""):
                        # idempoten: sudah diterima -> ok tanpa double
                        return JSONResponse({"ok": True, "already_paid": True, "kode": d.get("kode_pembayaran")})

        if not candidates:
            # tidak ada tagihan pending yang nominalnya cocok -> tetap 200 (jangan dianggap error)
            return JSONResponse({"ok": True, "no_match": True, "amount": amount})

        # ambil paling baru yang pending (FIFO = tagihan terbaru yang cocok)
        # KRITIS: tanpa reference exact, tolak bila >1 kandidat (anti klaim tagihan orang lain).
        if len(candidates) > 1:
            return JSONResponse({"ok": True, "no_match": True, "amount": amount, "alasan": "banyak kandidat tanpa reference"})
        target = candidates[0]
        # idempoten: bila sudah diterima skip
        with db() as c:
            fresh = c.execute("SELECT status FROM pembayaran WHERE id = ?", (target["id"],)).fetchone()
            if fresh and fresh["status"] == "diterima":
                return JSONResponse({"ok": True, "already_paid": True, "kode": target.get("kode_pembayaran")})
        _aktivasi_pembayaran(target, trx or data or payload, aktor="gopay.webhook")
        return JSONResponse({"ok": True, "activated": True, "kode": target.get("kode_pembayaran")})
    except Exception as e:
        # Jangan pernah 500 untuk ping — gateway retry = spam. Selalu 200 bila payload ping-like.
        try:
            tb = (await request.body()).decode("utf-8", errors="ignore") if hasattr(request, "body") else ""
            if "ping" in tb.lower():
                return JSONResponse({"ok": True, "pong": True})
        except Exception:
            pass
        return JSONResponse({"ok": False, "error": str(e)}, 500)


@app.get("/langganan/riwayat", response_class=HTMLResponse)
def riwayat_pembayaran(request: Request, info: str = "", error: str = ""):
    user, red = login_required(request)
    if red:
        return red
    u = dict(user)
    rows = []
    with db() as c:
        for r in c.execute(
            "SELECT p.*, l.paket_id FROM pembayaran p LEFT JOIN langganan l ON l.id = p.langganan_id"
            " WHERE p.user_id = ? ORDER BY p.id DESC", (u["id"],),
        ):
            d = dict(r)
            pk = ambil_paket(paket_id=d.get("paket_id"))
            d["jenis"] = "Paket"
            d["paket_nama"] = (pk or {}).get("nama") or "-"
            d["badge"], d["keterangan"] = status_pembayaran_teks(d)
            d["waktu"] = waktu_wib(d["dibuat_at"])
            d["nominal_tampil"] = rupiah(d["nominal"])
            d["kode_tampil"] = d.get("kode_pembayaran") or "-"
            d["tautan"] = "/langganan/bayar?kode=" + (d.get("kode_pembayaran") or "")
            rows.append(d)
        # PAYG topup ikut tampil agar histori lengkap (jenis dibedakan, tautan ke /payg/bayar)
        try:
            _ensure_payg_schema(c)
            for r in c.execute(
                "SELECT * FROM payg_topup WHERE user_id = ? ORDER BY id DESC", (u["id"],),
            ):
                d = dict(r)
                st = (d.get("status") or "").lower()
                badge = ("Pembayaran diterima" if st == "diterima"
                         else "Menunggu pembayaran" if st in ("menunggu", "menunggu_verifikasi") else st)
                ket = ("Saldo PAYG sudah masuk." if st == "diterima"
                       else "Saldo PAYG akan masuk otomatis setelah QRIS dibayar." if st in ("menunggu", "menunggu_verifikasi")
                       else "Topup perlu diperiksa.")
                rows.append({
                    "jenis": "Top-up PAYG",
                    "paket_nama": "-",
                    "badge": badge, "keterangan": ket,
                    "waktu": waktu_wib(d.get("dibuat_at")),
                    "nominal_tampil": rupiah(d.get("nominal") or 0),
                    "kode_tampil": d.get("kode") or "-",
                    "tautan": "/payg/bayar?kode=" + (d.get("kode") or ""),
                    "_sort": d.get("dibuat_at") or "",
                })
        except Exception:
            pass
    for d in rows:
        d.setdefault("_sort", d.get("dibuat_at") or "")
    rows.sort(key=lambda d: d.get("_sort") or "", reverse=True)
    return templates.TemplateResponse(
        "riwayat.html", {"request": request, "user": u, "rows": rows, "info": info, "error": error},
    )


@app.get("/bukti/{pembayaran_id}")
def lihat_bukti(request: Request, pembayaran_id: int):
    user, red = login_required(request)
    if red:
        return red
    with db() as c:
        r = c.execute("SELECT * FROM pembayaran WHERE id = ?", (pembayaran_id,)).fetchone()
    if not r or not r["bukti_path"]:
        return Response(status_code=404)
    if not (user["is_admin"] or r["user_id"] == user["id"]):
        return Response(status_code=403)
    if not os.path.exists(r["bukti_path"]):
        return Response(status_code=404)
    return FileResponse(r["bukti_path"], media_type="image/png" if r["bukti_path"].endswith(".png") else "image/jpeg")


# ---------------------------------------------------------------- pengaturan
@app.get("/pengaturan", response_class=HTMLResponse)
def halaman_pengaturan(request: Request, info: str = "", error: str = ""):
    user, red = login_required(request)
    if red:
        return red
    u = dict(user)
    return templates.TemplateResponse(
        "pengaturan.html",
        {"request": request, "user": u, "info": info, "error": error,
         "nomor_bot": u.get("nomor_bot") or u.get("merchant_session") or "",
         "nomor_admin": u.get("nomor_admin") or ""},
    )


@app.post("/pengaturan/password")
def ganti_password(request: Request, password_lama: str = Form(...), password_baru: str = Form(...),
                   ulangi_password: str = Form(...)):
    user, red = login_required(request)
    if red:
        return red
    u = dict(user)
    _, dk = hash_password(password_lama, u["salt"])
    galat = ""
    if not hmac_compare(dk, u["password_hash"]):
        galat = "Password lama tidak cocok."
    elif len(password_baru) < 8:
        galat = "Password baru minimal 8 karakter."
    elif password_baru != ulangi_password:
        galat = "Konfirmasi password tidak sama."
    if galat:
        return templates.TemplateResponse(
            request, "pengaturan.html",
            {"user": u, "info": "", "error": galat,
             "nomor_bot": u.get("nomor_bot") or u.get("merchant_session") or "",
             "nomor_admin": u.get("nomor_admin") or ""}, status_code=400)
    salt, dk_baru = hash_password(password_baru)
    with db() as c:
        c.execute("UPDATE users SET password_hash = ?, salt = ? WHERE id = ?", (dk_baru, salt, u["id"]))
    audit(u["username"], "user.ganti_password", f"user:{u['id']}")
    return RedirectResponse("/pengaturan?info=" + "Password berhasil diganti.", status_code=303)


@app.post("/pengaturan/nomor-bot")
def ganti_nomor_bot(request: Request, nomor_bot_baru: str = Form(...), konfirmasi_putus: str = Form("")):
    user, red = login_required(request)
    if red:
        return red
    u = dict(user)
    lama = u.get("nomor_bot") or u.get("merchant_session") or ""
    baru = norm_phone(nomor_bot_baru)
    galat = ""
    if not baru:
        galat = "Nomor bot tidak valid (contoh: 081234567890)."
    elif baru == (u.get("nomor_admin") or ""):
        galat = "Nomor bot baru tidak boleh sama dengan nomor admin."
    elif not lama:
        galat = "Nomor bot lama belum tersimpan."
    elif norm_phone(konfirmasi_putus) != lama:
        galat = "Konfirmasi pemutusan nomor lama belum sesuai. Ulangi dari awal."
    if galat:
        return RedirectResponse("/pengaturan?error=" + galat, status_code=303)

    # putuskan koneksi nomor lama, buat koneksi untuk nomor baru (sebisanya)
    try:
        with waha_client() as c:
            c.delete(f"/api/sessions/{lama}")
    except Exception:
        pass
    with db() as c:
        c.execute("UPDATE users SET nomor_bot = ?, merchant_session = ? WHERE id = ?", (baru, baru, u["id"]))
        c.execute("UPDATE users SET onboarding_step = MAX(COALESCE(onboarding_step,0), 3) WHERE id = ?", (u["id"],))
    try:
        upsert_merchant(baru, u.get("nama_merchant") or "", u.get("nomor_admin") or "", u.get("link_spreadsheet") or "")
    except Exception:
        pass
    audit(u["username"], "merchant.ganti_nomor_bot", f"user:{u['id']}", {"lama": lama, "baru": baru})
    return RedirectResponse("/dashboard?info=" + f"Nomor bot berhasil diganti menjadi {baru}. Sambungkan ulang nomor baru ke WhatsApp.", status_code=303)


# ---------------------------------------------------------------- lupa password & bantuan
@app.get("/lupa-password", response_class=HTMLResponse)
def lupa_password_page(request: Request, info: str = ""):
    return templates.TemplateResponse("lupa_password.html", {"request": request, "info": info, "error": ""})


@app.post("/lupa-password")
def lupa_password_kirim(request: Request, username: str = Form("")):
    s = get_settings()
    audit("system", "user.lupa_password", f"username:{(username or '').strip().lower()[:32]}")
    pesan = ("Bila username Anda terdaftar, panduan penggantian password akan dikirim dalam beberapa menit. "
             f"Bila tidak ada pesan masuk, hubungi kami di {s['kontak_bantuan']}.")
    return templates.TemplateResponse("lupa_password.html", {"request": request, "info": pesan, "error": ""})


@app.get("/bantuan", response_class=HTMLResponse)
def halaman_bantuan(request: Request):
    s = get_settings()
    return templates.TemplateResponse(
        "bantuan.html", {"request": request, "user": current_user(request), "s": s},
    )


# ---------------------------------------------------------------- admin: paket
@app.get("/admin/paket", response_class=HTMLResponse)
def admin_paket(request: Request, info: str = ""):
    user, red = require_admin(request)
    if red:
        return red
    rows = daftar_paket(aktif_only=False)
    for r in rows:
        r["harga_tampil"] = rupiah(r["harga_bulan"])
        r["kuota_tampil"] = ribuan(r["limit_pesan_bulan"])
    return templates.TemplateResponse(
        "admin_paket.html",
        {"request": request, "user": user, "paket_list": rows, "s": get_settings(), "info": info},
    )


@app.post("/admin/paket/{paket_id}")
def admin_paket_simpan(request: Request, paket_id: int, nama: str = Form(...), harga_langganan: str = Form(...),
                       masa_langganan_hari: str = Form(...), kuota_balasan: str = Form(...),
                       tampil: str = Form("")):
    user, red = require_admin(request)
    if red:
        return JSONResponse({"ok": False, "error": "Tidak berwenang."}, 403)
    errors = []
    if not nama.strip():
        errors.append("Nama paket wajib diisi.")
    if not re.fullmatch(r"\d+", harga_langganan.strip()):
        errors.append("Harga harus angka tanpa titik.")
    if not re.fullmatch(r"\d+", masa_langganan_hari.strip()):
        errors.append("Masa berlaku harus angka.")
    if not re.fullmatch(r"\d+", kuota_balasan.strip()):
        errors.append("Kuota balasan bot harus angka.")
    if errors:
        return JSONResponse({"ok": False, "error": " ".join(errors)}, 400)
    with db() as c:
        row = c.execute("SELECT * FROM paket WHERE id = ?", (paket_id,)).fetchone()
        if not row:
            return JSONResponse({"ok": False, "error": "Paket tidak ditemukan."}, 404)
        c.execute(
            "UPDATE paket SET nama = ?, harga_bulan = ?, masa_langganan_hari = ?, limit_pesan_bulan = ?,"
            " limit_token_bulan = ?, aktif = ? WHERE id = ?",
            (nama.strip(), int(harga_langganan), int(masa_langganan_hari), int(kuota_balasan),
             int(kuota_balasan) * 1500, 1 if tampil else 0, paket_id),
        )
    audit(user["username"], "paket.ubah", f"paket:{paket_id}",
          {"nama": nama.strip(), "harga": harga_langganan, "kuota": kuota_balasan})
    return JSONResponse({"ok": True, "message": "Pengaturan paket tersimpan. Harga baru berlaku untuk pembelian berikutnya."})


@app.post("/admin/rekening")
def admin_rekening_simpan(request: Request, nama_bank: str = Form(...), nomor_rekening: str = Form(...),
                          atas_nama: str = Form(...)):
    user, red = require_admin(request)
    if red:
        return JSONResponse({"ok": False, "error": "Tidak berwenang."}, 403)
    set_setting("nama_bank", nama_bank.strip())
    set_setting("nomor_rekening", re.sub(r"\s", "", nomor_rekening))
    set_setting("atas_nama", atas_nama.strip())
    audit(user["username"], "pengaturan.rekening", "")
    return JSONResponse({"ok": True, "message": "Rekening tujuan transfer tersimpan."})


# ---------------------------------------------------------------- admin: verifikasi pembayaran
@app.get("/admin/pembayaran", response_class=HTMLResponse)
def admin_pembayaran(request: Request, info: str = "", detail: int = 0):
    user, red = require_admin(request)
    if red:
        return red
    rows = []
    with db() as c:
        for r in c.execute(
            "SELECT p.*, u.username, l.paket_id, l.berakhir_at FROM pembayaran p"
            " JOIN users u ON u.id = p.user_id LEFT JOIN langganan l ON l.id = p.langganan_id"
            " ORDER BY p.id DESC",
        ):
            d = dict(r)
            pk = ambil_paket(paket_id=d.get("paket_id"))
            d["paket_nama"] = (pk or {}).get("nama") or "-"
            d["badge"], d["keterangan"] = status_pembayaran_teks(d)
            d["waktu"] = waktu_wib(d["dibuat_at"])
            d["nominal_tampil"] = rupiah(d["nominal"])
            rows.append(d)
    antre = [r for r in rows if r["status"] == "menunggu" and r.get("bukti_path")]
    terpilih = next((r for r in rows if detail and r["id"] == detail), (antre[0] if antre else None))
    return templates.TemplateResponse(
        "admin_pembayaran.html",
        {"request": request, "user": user, "rows": rows, "antre": len(antre),
         "terpilih": terpilih, "info": info},
    )


@app.post("/admin/pembayaran/{pembayaran_id}/verifikasi")
def admin_pembayaran_verifikasi(request: Request, pembayaran_id: int,
                                keputusan: str = Form(...), alasan: str = Form("")):
    user, red = require_admin(request)
    if red:
        return red
    keputusan = (keputusan or "").strip().lower()
    if keputusan not in ("diterima", "ditolak"):
        return RedirectResponse("/admin/pembayaran?info=" + "Keputusan tidak dikenal.", status_code=303)
    if keputusan == "ditolak" and not (alasan or "").strip():
        return RedirectResponse(f"/admin/pembayaran?detail={pembayaran_id}&info=" + "Alasan penolakan wajib diisi.", status_code=303)

    with db() as c:
        p = c.execute("SELECT * FROM pembayaran WHERE id = ?", (pembayaran_id,)).fetchone()
        if not p:
            return RedirectResponse("/admin/pembayaran?info=" + "Pembayaran tidak ditemukan.", status_code=303)
        p = dict(p)
        if p["status"] != "menunggu":
            return RedirectResponse("/admin/pembayaran?info=" + "Pembayaran ini sudah diproses oleh admin lain. Muat ulang halaman.", status_code=303)
        if keputusan == "ditolak":
            c.execute("UPDATE pembayaran SET status = 'ditolak', diverifikasi_oleh = ?, catatan = ?,"
                      " diputuskan_at = ? WHERE id = ?",
                      (user["username"], (alasan or "").strip(), now_iso(), pembayaran_id))
            c.execute("UPDATE langganan SET status = 'menunggu_pembayaran', diperbarui_at = ? WHERE id = ?",
                      (now_iso(), p.get("langganan_id")))
            info = "Pembayaran ditolak. Pengguna diminta mengunggah bukti ulang."
        else:
            c.execute("UPDATE pembayaran SET status = 'diterima', diverifikasi_oleh = ?, catatan = ?,"
                      " diputuskan_at = ? WHERE id = ?",
                      (user["username"], (alasan or "").strip(), now_iso(), pembayaran_id))
            lg = c.execute("SELECT * FROM langganan WHERE id = ?", (p.get("langganan_id"),)).fetchone()
            sekarang = datetime.now(timezone.utc)
            dasar = sekarang
            if lg and _dt(lg["berakhir_at"]) and _dt(lg["berakhir_at"]) > sekarang:
                dasar = _dt(lg["berakhir_at"])
            masa = 30
            if lg and lg["paket_id"]:
                pk = ambil_paket(paket_id=lg["paket_id"])
                masa = int((pk or {}).get("masa_langganan_hari") or 30)
            berakhir = (dasar + timedelta(days=masa)).isoformat()
            mulai = (lg["mulai_at"] if lg else now_iso())
            if lg and _dt(lg["berakhir_at"]) and _dt(lg["berakhir_at"]) <= sekarang:
                mulai = now_iso()
            c.execute("UPDATE langganan SET status = 'aktif', mulai_at = ?, berakhir_at = ?, dibayar_at = ?,"
                      " diperbarui_at = ? WHERE id = ?",
                      (mulai, berakhir, now_iso(), now_iso(), p.get("langganan_id")))
            if lg:
                c.execute("UPDATE users SET langganan_expires_at = ?, paket_id = COALESCE(?, paket_id) WHERE id = ?",
                          (berakhir, lg["paket_id"], p["user_id"]))
            info = f"Pembayaran diterima. Langganan aktif sampai {tanggal_id(berakhir)}."
    audit(user["username"], "pembayaran.verifikasi", f"pembayaran:{pembayaran_id}",
          {"keputusan": keputusan, "alasan": (alasan or "").strip()})
    if keputusan == "diterima":
        with db() as c:
            u = c.execute("SELECT * FROM users WHERE id = ?", (p["user_id"],)).fetchone()
        if u:
            # FIX 2 2026-10-09: self-heal drift + sinkron limit merchant
            rekonsiliasi_masa_aktif(dict(u))
    return RedirectResponse("/admin/pembayaran?info=" + info, status_code=303)


# ---------------------------------------------------------------- admin: perpanjang manual
@app.get("/admin/engine", response_class=HTMLResponse)
def admin_engine_page(request: Request):
    user, red = require_admin(request)
    if red:
        return red
    with db() as c:
        row = c.execute("SELECT value FROM settings WHERE key='engine_active'").fetchone()
        active = (row["value"] if row else "n8n").strip().lower() if row else "n8n"
        row2 = c.execute("SELECT value FROM settings WHERE key='engine_fastapi_url'").fetchone()
        fastapi_url = (row2["value"] if row2 else "http://umkm-engine:8000/webhook/chat-mpwa-umkm").strip()
        n8n_url = c.execute("SELECT value FROM settings WHERE key='n8n_url_display'").fetchone()
        # count sessions
        cnt_panel = c.execute("SELECT COUNT(*) FROM users WHERE merchant_session IS NOT NULL AND merchant_session != ''").fetchone()[0]
    # wa_merchant count
    cnt_merchant = 0
    try:
        import psycopg as _pg
        dsn = PG_DSN
        conn = _pg.connect(dsn, connect_timeout=5) if dsn else _pg.connect(connect_timeout=5)
        with conn as cc:
            cnt_merchant = cc.execute("SELECT COUNT(*) FROM wa_merchant").fetchone()[0]
        conn.close()
    except Exception:
        pass
    current_webhook = _n8n_mpwa_webhook_default()
    html = f"""<!DOCTYPE html><html lang="id"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Engine — CSku</title>
<style>
:root{{--bg:#0F172A;--card:#1B2336;--border:#334155;--fg:#F8FAFC;--muted:#94A3B8;--accent:#22C55E;--accent2:#3B82F6;--radius:12px}}
*{{box-sizing:border-box}}body{{margin:0;font-family:system-ui,sans-serif;background:var(--bg);color:var(--fg);padding:24px}}
a{{color:var(--accent)}}
.card{{background:var(--card);border:1px solid var(--border);border-radius:var(--radius);padding:20px;max-width:760px;margin:0 auto 16px}}
h1{{margin:0 0 8px;font-size:22px}}h2{{margin:16px 0 8px;font-size:16px;color:var(--muted)}}
.badge{{display:inline-block;padding:4px 10px;border-radius:999px;font-size:12px;font-weight:700}} 
.badge-n8n{{background:#1e3a5f;color:#93c5fd;border:1px solid #334155}} .badge-fastapi{{background:#0f3a1e;color:#86efac;border:1px solid #334155}}
.btn{{padding:10px 18px;border-radius:10px;border:1px solid var(--border);cursor:pointer;font-weight:700}}
.btn-primary{{background:var(--accent);color:#0F172A;border-color:var(--accent)}} .btn-ghost{{background:transparent;color:var(--fg)}}
input[type=text]{{width:100%;padding:10px 12px;border-radius:10px;border:1px solid var(--border);background:#0F172A;color:var(--fg)}}
.row{{display:flex;gap:12px;align-items:center;flex-wrap:wrap}}
.kv{{display:flex;justify-content:space-between;padding:6px 0;border-bottom:1px solid #1e293b;font-size:13px}} .kv span:last-child{{color:var(--muted)}}
</style></head><body>
<div class="card">
  <div style="display:flex;justify-content:space-between;align-items:center">
    <div><h1>⚙️ Engine Chat UMKM</h1><div style="color:var(--muted);font-size:13px">Saklar n8n ↔ FastAPI — 1 frontend <b>csku.sidajaya.shop</b> tetap. Bilang "ganti ke n8n / fastapi" juga bisa.</div></div>
    <a href="/admin" style="font-size:13px">← Kembali Admin</a>
  </div>
  <div style="margin:16px 0;padding:12px;background:#0F172A;border:1px solid var(--border);border-radius:10px">
    <div style="font-size:13px;color:var(--muted)">Engine aktif sekarang</div>
    <div style="margin-top:6px"><span class="badge {'badge-fastapi' if active=='fastapi' else 'badge-n8n'}">{{'FASTAPI ⚡' if active=='fastapi' else 'N8N — 109 nodes'}}</span>
      <span style="margin-left:8px;font-size:12px;color:var(--muted)">webhook → {current_webhook}</span></div>
  </div>
  <div class="kv"><span>Merchant di panel.db</span><span>{cnt_panel}</span></div>
  <div class="kv"><span>Merchant di wa_merchant</span><span>{cnt_merchant}</span></div>
  <div class="kv"><span>URL FastAPI</span><span style="font-family:monospace;font-size:11px">{fastapi_url}</span></div>
  <h2>Ganti engine</h2>
  <form method="post" action="/admin/engine/switch" style="display:flex;gap:10px;flex-wrap:wrap;margin-top:8px">
    <button name="target" value="n8n" class="btn {'btn-primary' if active!='fastapi' else 'btn-ghost'}" type="submit">↩️ Pakai n8n (109 nodes)</button>
    <button name="target" value="fastapi" class="btn {'btn-primary' if active=='fastapi' else 'btn-ghost'}" type="submit">⚡ Pakai FastAPI Engine</button>
  </form>
  <div style="font-size:12px;color:var(--muted);margin-top:8px">Mengganti akan memindahkan webhook MPWA semua merchant ke URL engine yang dipilih. Tidak perlu scan QR ulang.</div>
  <h2>URL FastAPI</h2>
  <form method="post" action="/admin/engine/url" style="margin-top:8px">
    <input type="text" name="url" value="{fastapi_url}" placeholder="http://umkm-engine:8000/webhook/chat-mpwa-umkm">
    <button class="btn btn-ghost" type="submit" style="margin-top:8px">Simpan URL</button>
  </form>
</div>
</body></html>"""
    return HTMLResponse(html)

@app.post("/admin/engine/switch")
def admin_engine_switch(request: Request, target: str = Form("")):
    user, red = require_admin(request)
    if red:
        return red
    target = (target or "").strip().lower()
    if target not in ("n8n", "fastapi"):
        return JSONResponse({"ok": False, "error": "target harus n8n atau fastapi"}, 400)
    # if fastapi but engine not yet deployed, warn but still allow (will fallback)
    res = _switch_all_mpwa_webhooks(target)
    # PRG
    return RedirectResponse("/admin/engine?switched=" + target, status_code=303)

@app.post("/admin/engine/url")
def admin_engine_url(request: Request, url: str = Form("")):
    user, red = require_admin(request)
    if red:
        return red
    url = (url or "").strip()
    if not url or not url.startswith("http"):
        return RedirectResponse("/admin/engine?err=url", status_code=303)
    with db() as c:
        c.execute("INSERT INTO settings (key,value) VALUES ('engine_fastapi_url',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (url.rstrip("/"),))
    return RedirectResponse("/admin/engine?saved=1", status_code=303)

@app.get("/api/admin/engine/status")
def api_engine_status(request: Request):
    user, red = require_admin(request)
    if red:
        return JSONResponse({"ok": False}, 403)
    with db() as c:
        r = c.execute("SELECT value FROM settings WHERE key='engine_active'").fetchone()
        active = (r["value"] if r else "n8n").strip().lower() if r else "n8n"
        r2 = c.execute("SELECT value FROM settings WHERE key='engine_fastapi_url'").fetchone()
        url = (r2["value"] if r2 else "").strip()
    return JSONResponse({"ok": True, "engine_active": active, "engine_fastapi_url": url, "current_webhook": _n8n_mpwa_webhook_default()})

@app.post("/admin/users/{uid}/perpanjang")
def admin_perpanjang(request: Request, uid: int, tambah_hari: str = Form(...), alasan: str = Form(""),
                     reset_kuota: str = Form(""), format: str = ""):
    user, red = require_admin(request)
    ingin_json = _admin_butuh_json(request, format)
    if red:
        return _admin_json_ditolak(red) if ingin_json else red
    with db() as c:
        u = c.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
        if not u:
            if ingin_json:
                return JSONResponse({"ok": False, "error": "Pengguna tidak ditemukan."}, 404)
            return RedirectResponse("/admin/users?info=" + "Pengguna tidak ditemukan.", status_code=303)
        u = dict(u)
        try:
            hari = int(re.sub(r"\D", "", tambah_hari) or 0)
        except Exception:
            hari = 0
        if hari <= 0:
            if ingin_json:
                return JSONResponse({"ok": False, "error": "Tambah masa aktif harus angka lebih dari 0."}, 400)
            return RedirectResponse(f"/admin/users/{uid}?info=" + "Tambah masa aktif harus angka lebih dari 0.", status_code=303)
        sekarang = datetime.now(timezone.utc)
        dasar = sekarang
        # FIX akar: dasar = MAX(langganan_expires_at, trial_expires_at) jika keduanya ada
        for _k in ("langganan_expires_at", "trial_expires_at"):
            if _dt(u.get(_k)) and _dt(u.get(_k)) > dasar:
                dasar = _dt(u.get(_k))
        baru = (dasar + timedelta(days=hari)).isoformat()
        c.execute("UPDATE users SET langganan_expires_at = ?,"
                  " paket_id = COALESCE(paket_id, (SELECT id FROM paket WHERE kode = 'kios')) WHERE id = ?",
                  (baru, uid))
        lg = c.execute("SELECT * FROM langganan WHERE user_id = ? AND status = 'aktif' ORDER BY id DESC LIMIT 1",
                       (uid,)).fetchone()
        if lg:
            if reset_kuota:
                c.execute("UPDATE langganan SET mulai_at = ?, berakhir_at = ?, diperbarui_at = ?, catatan = ? WHERE id = ?",
                          (now_iso(), baru, now_iso(), (alasan or "").strip() or "perpanjangan manual", lg["id"]))
            else:
                c.execute("UPDATE langganan SET berakhir_at = ?, diperbarui_at = ?, catatan = ? WHERE id = ?",
                          (baru, now_iso(), (alasan or "").strip() or "perpanjangan manual", lg["id"]))
        else:
            pk = c.execute("SELECT id FROM paket WHERE kode = 'kios'").fetchone()
            c.execute(
                "INSERT INTO langganan (user_id, paket_id, status, sumber, mulai_at, berakhir_at, nominal,"
                " mata_uang, catatan, dibuat_at, diperbarui_at)"
                " VALUES (?, ?, 'aktif', 'manual', ?, ?, 0, 'IDR', ?, ?, ?)",
                (uid, (pk["id"] if pk else None), now_iso(), baru, (alasan or "").strip() or "perpanjangan manual",
                 now_iso(), now_iso()),
            )
    audit(user["username"], "langganan.perpanjang", f"user:{uid}", {"hari": hari, "sampai": baru,
                                                                   "reset_kuota": bool(reset_kuota),
                                                                   "alasan": (alasan or "").strip()})
    # FIX akar 2026-10-03: sinkron pakai data fresh + sinkron trial jika tidak ada langganan aktif
    try:
        with db() as c2:
            u2 = c2.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            if u2:
                # FIX 2 2026-10-09: self-heal + sinkron limit merchant
                rekonsiliasi_masa_aktif(dict(u2))
    except Exception:
        try:
            rekonsiliasi_masa_aktif(dict(u) | {"langganan_expires_at": baru})
        except Exception:
            pass
    pesan = f"Masa aktif {u['username']} diperpanjang {hari} hari, sampai {tanggal_id(baru)}."
    if ingin_json:
        return JSONResponse({"ok": True, "message": pesan, "langganan_expires_at": baru,
                             "sampai_tanggal": tanggal_id(baru)})
    return RedirectResponse(f"/admin/users/{uid}?info=" + pesan, status_code=303)
