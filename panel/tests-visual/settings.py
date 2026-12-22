"""Konstanta harness uji visual panel umkmku.

Semua path di-bind-mount ke /out di dalam container (read-write), jadi hasil
(screenshot + JSON + report.html) muncul di folder tests-visual/ di VPS.

Mode target:
  local  -> http://umkm-panel:8000   (container, jaringan umkm-panel_default)
  public -> https://umkmku.sidajaya.shop (lewat Cloudflare, untuk bukti "hidup di internet")

Mode default: local (deterministik, tanpa Cloudflare).
Override: env BASE_URL atau --mode public/--mode local.
"""
import os

APP_DIR = os.environ.get("APP_DIR", "/app")           # berisi main.py + templates
DATA_DIR = os.environ.get("DATA_DIR", "/out/.data")    # DB + upload, ditulis harness
SEED_DIR = os.environ.get("SEED_DIR", "/out/seed")     # main.py versi seed (untuk bikin token)
OUT_DIR = os.environ.get("OUT_DIR", "/out")            # akar hasil
SHOT_DIR = os.path.join(OUT_DIR, "screenshots")
AXE_PATH = os.environ.get("AXE_PATH", "/opt/harness/vendor/axe.min.js")

LOCAL_URL = os.environ.get("LOCAL_URL", "http://umkm-panel:8000")
PUBLIC_URL = "https://umkmku.sidajaya.shop"

VIEWPORTS = {
    "mobile":  {"width": 390,  "height": 844, "is_mobile": True,  "device_scale_factor": 2},
    "tablet":  {"width": 768,  "height": 1024, "is_mobile": False, "device_scale_factor": 2},
    "desktop": {"width": 1280, "height": 800,  "is_mobile": False, "device_scale_factor": 1},
}

# Halaman yang diuji.
#  - role=public  : bisa diakses tanpa login (route langsung).
#  - role=admin   : butuh akun admin (token admin seed).
#  - role=merchant: butuh akun merchant (token merchant seed).
#  - empty=...    : query/path untuk memicu versi "kosong" bila route mendukung.
PAGES = [
    # ---- publik ----
    {"id": "landing",  "role": "public",  "path": "/",              "name": "Landing (beranda)"},
    {"id": "login",    "role": "public",  "path": "/login",         "name": "Masuk"},
    {"id": "register", "role": "public",  "path": "/register",      "name": "Daftar"},
    {"id": "lupa",     "role": "public",  "path": "/lupa-password", "name": "Lupa password"},

    # ---- merchant (login) ----
    {"id": "dashboard",    "role": "merchant", "path": "/dashboard",       "name": "Dashboard"},
    {"id": "mulai",        "role": "merchant", "path": "/mulai",           "name": "Lengkapi data toko (langkah 1)"},
    {"id": "mulai_l2",     "role": "merchant", "path": "/mulai?langkah=2", "name": "Lengkapi data toko (langkah 2)"},
    {"id": "mulai_l3",     "role": "merchant", "path": "/mulai?langkah=3", "name": "Lengkapi data toko (langkah 3)"},
    {"id": "mulai_l4",     "role": "merchant", "path": "/mulai?langkah=4", "name": "Lengkapi data toko (langkah 4)"},
    {"id": "langganan",    "role": "merchant", "path": "/langganan",       "name": "Langganan"},
    {"id": "riwayat",      "role": "merchant", "path": "/langganan/riwayat", "name": "Riwayat pembayaran"},
    {"id": "pengaturan",   "role": "merchant", "path": "/pengaturan",      "name": "Pengaturan"},
    {"id": "bantuan",      "role": "merchant", "path": "/bantuan",         "name": "Bantuan"},
    # versi "kosong" untuk state lengkap (tabel kosong)
    {"id": "riwayat_empty", "role": "merchant_empty", "path": "/langganan/riwayat",
     "name": "Riwayat pembayaran (kosong)"},

    # ---- admin ----
    {"id": "admin_users",      "role": "admin", "path": "/admin/users",     "name": "Admin - Pengguna"},
    {"id": "admin_user_detail","role": "admin", "path": "/admin/users/{uid}", "name": "Admin - Detail pengguna"},
    {"id": "admin_subscription","role": "admin", "path": "/admin/subscription", "name": "Admin - Langganan"},
    {"id": "admin_paket",      "role": "admin", "path": "/admin/paket",     "name": "Admin - Biaya paket"},
    {"id": "admin_pembayaran", "role": "admin", "path": "/admin/pembayaran","name": "Admin - Pembayaran"},
    {"id": "admin_engine",     "role": "admin", "path": "/admin/engine",    "name": "Admin - Mesin"},
]