#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Rekonsiliasi masa aktif UMKM (read-only-first, default DRY-RUN).

Membandingkan:
  - PANEL  (SQLite /data/panel.db)          -> users.langganan_expires_at, users.trial_expires_at
  - ENGINE (Postgres wa_merchant)           -> wa_merchant.berlaku_sampai (di-key via session)

Tujuan: mendeteksi "drift" di mana panel menganggap langganan sudah habis/NULL
padahal engine masih aktif (bot jalan, dashboard mati).

Default = DRY-RUN (hanya laporan, tidak menulis).
--apply   = menulis users.langganan_expires_at = max(langganan aktif berakhir_at,
            trial_expires_at, engine berlaku_sampai) bila saat ini NULL atau
            lebih kecil dari nilai target. Lalu verifikasi ulang.

Exit code: 0 = tidak ada drift; 2 = ada drift (dry-run).

Skrip ini TIDAK mengubah main.py engine/panel. Hanya baca-tulis kolom panel.
"""
import argparse
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone, timedelta

PANEL_CONTAINER = os.environ.get("PANEL_CONTAINER", "umkm-panel")
PANEL_DB = os.environ.get("PANEL_DB", "/data/panel.db")


# ---------------------------------------------------------------- panel (sqlite)
def panel_rows():
    """Baca users + langganan dari SQLite panel via container panel."""
    sql = r"""
import sqlite3, json, datetime
c = sqlite3.connect("/data/panel.db")
c.row_factory = sqlite3.Row
users = [dict(r) for r in c.execute(
    "SELECT id, username, merchant_session, trial_expires_at, langganan_expires_at, is_admin, aktif FROM users ORDER BY id")]
# langganan terbaik per user: prioritaskan status='aktif', ambil berakhir_at terbesar
lang = {}
for r in c.execute(
    "SELECT user_id, berakhir_at, status, sumber FROM langganan "
    "WHERE status='aktif' AND berakhir_at IS NOT NULL ORDER BY user_id"):
    uid = r["user_id"]
    cur = lang.get(uid)
    if cur is None or (r["berakhir_at"] or "") > (cur or ""):
        lang[uid] = r["berakhir_at"]
print(json.dumps({"users": users, "langganan_aktif": lang}))
"""
    out = subprocess.run(
        ["docker", "exec", "-i", PANEL_CONTAINER, "python3", "-c", sql],
        capture_output=True, text=True, check=True,
    ).stdout
    import json
    return json.loads(out)


def panel_apply(updates):
    """updates: {user_id: iso_string}. Return jumlah baris ter-update."""
    import json
    payload = json.dumps(updates)
    sql = r"""
import sqlite3, json, sys
updates = json.loads(sys.argv[1])
c = sqlite3.connect("/data/panel.db")
cur = c.cursor()
n = 0
for uid, val in updates.items():
    cur.execute("UPDATE users SET langganan_expires_at=? WHERE id=?", (val, int(uid)))
    n += cur.rowcount
c.commit()
c.close()
print(n)
"""
    out = subprocess.run(
        ["docker", "exec", "-i", PANEL_CONTAINER, "python3", "-c", sql, payload],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    return int(out or 0)


# ---------------------------------------------------------------- engine (postgres)
def engine_rows():
    """Baca wa_merchant.session + berlaku_sampai dari Postgres lewat container panel."""
    sql = r"""
import os, json, psycopg
conn = psycopg.connect(
    host=os.environ["PGHOST"], port=os.environ.get("PGPORT", "5432"),
    user=os.environ["PGUSER"], password=os.environ.get("PGPASSWORD"),
    dbname=os.environ["PGDATABASE"])
cur = conn.cursor()
cur.execute("SELECT session, user_id, aktif, berlaku_sampai FROM wa_merchant WHERE session IS NOT NULL")
out = {}
for s, uid, aktif, berlaku in cur.fetchall():
    out[s] = {"session": s, "user_id": uid, "aktif": aktif,
              "berlaku_sampai": berlaku.isoformat() if berlaku else None}
print(json.dumps(out))
"""
    out = subprocess.run(
        ["docker", "exec", "-i", PANEL_CONTAINER, "python3", "-c", sql],
        capture_output=True, text=True, check=True,
    ).stdout
    import json
    return json.loads(out)


# ---------------------------------------------------------------- helpers
def parse_dt(s):
    if not s:
        return None
    if isinstance(s, datetime):
        dt = s
    else:
        t = s.strip()
        if t.endswith("Z"):
            t = t[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(t)
        except ValueError:
            for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%d %H:%M:%S%z",
                        "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
                try:
                    dt = datetime.strptime(t, fmt)
                    break
                except ValueError:
                    continue
            else:
                return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso_utc(dt):
    return dt.astimezone(timezone.utc).isoformat()


def fmt(dt):
    if dt is None:
        return "-"
    return dt.strftime("%Y-%m-%dT%H:%M:%S%z")


# ---------------------------------------------------------------- notifikasi
ENV_FILES = [
    "/var/lib/docker/volumes/hermes_hermes-data/_data/.env",
    "/opt/hermes/.env",
]


def load_env_files():
    """Muat env Telegram dari file env yang sudah ada (cron env kosong)."""
    for p in ENV_FILES:
        if not os.path.isfile(p):
            continue
        try:
            with open(p, errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k = k.strip()
                    if k.startswith("export "):
                        k = k[7:].strip()
                    if k and k not in os.environ:
                        os.environ[k] = v.strip().strip('"').strip("'")
        except Exception:
            pass


def notify_telegram(msg):
    """Kirim notifikasi Telegram bila token tersedia. Return True bila terkirim.

    Memakai urllib (bukan curl) agar token tidak bocor ke argv/process list.
    """
    import urllib.parse
    import urllib.request

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    users = os.environ.get("TELEGRAM_ALLOWED_USERS", "").strip()
    if not token or not users:
        return False
    ok = False
    for chat in users.replace(",", " ").split():
        if not chat:
            continue
        data = urllib.parse.urlencode(
            {"chat_id": chat, "text": msg}
        ).encode()
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            with urllib.request.urlopen(url, data=data, timeout=15) as resp:
                if resp.status == 200:
                    ok = True
        except Exception as e:  # noqa: BLE001
            print(f"notif telegram gagal: {e}", file=sys.stderr)
    return ok


def main():
    load_env_files()
    ap = argparse.ArgumentParser(description="Rekonsiliasi masa aktif UMKM (panel vs engine)")
    ap.add_argument("--apply", action="store_true", help="Tulis koreksi ke panel (default: dry-run)")
    ap.add_argument("--quiet", action="store_true", help="Ringkas: hanya baris drift + total")
    ap.add_argument("--watchdog", action="store_true",
                    help="Mode alarm: hanya laporkan panel NULL padahal engine aktif, kirim notifikasi, exit!=0 bila ada")
    args = ap.parse_args()

    now = datetime.now(timezone.utc)
    ts = now.strftime("%Y-%m-%d %H:%M:%S%z")

    panel = panel_rows()
    engine = engine_rows()
    by_session = {m["session"]: m for m in engine.values() if m.get("session")}

    print(f"[{ts}] === REKONSILIASI MASA AKTIF UMKM ({'APPLY' if args.apply else 'DRY-RUN'}) ===")
    print(f"panel users={len(panel['users'])}  engine merchants={len(by_session)}")

    header = ("user_id", "session", "panel_expiry", "engine_berlaku_sampai", "status")
    rows = []
    updates = {}
    drift = 0

    for u in panel["users"]:
        if u.get("is_admin"):
            continue
        uid = u["id"]
        ses = u.get("merchant_session")
        if not ses:
            continue  # tidak punya sesi engine
        eng = by_session.get(ses)
        if eng is None:
            continue  # tidak ada padanan engine

        panel_dt = parse_dt(u.get("langganan_expires_at"))
        trial_dt = parse_dt(u.get("trial_expires_at"))
        eng_dt = parse_dt(eng.get("berlaku_sampai"))
        lang_dt = parse_dt(panel["langganan_aktif"].get(str(uid)) or panel["langganan_aktif"].get(uid))

        # target = nilai terbesar dari sumber yang valid
        candidates = [d for d in (lang_dt, trial_dt, eng_dt) if d is not None]
        target = max(candidates) if candidates else None

        status = "OK"
        need = False
        if eng_dt is None:
            status = "engine_kosong"
        elif panel_dt is None:
            if eng_dt > now:
                status = "DRIFT_NULL_panel"      # panel NULL, engine masih aktif
                need = target is not None
        elif panel_dt < eng_dt - timedelta(seconds=1):
            if eng_dt > now:
                status = f"DRIFT_panel_lebih_pendek"
                need = target is not None

        if need:
            updates[uid] = iso_utc(target)
            drift += 1

        rows.append((uid, ses or "-", fmt(panel_dt), fmt(eng_dt), status))

    for r in rows:
        if args.quiet and r[4] == "OK":
            continue
        print("  {:<7} {:<16} {:<26} {:<26} {}".format(*r))

    print(f"--- total: {len(rows)} dibandingkan, {drift} drift ---")

    if args.watchdog:
        # Alarm: panel NULL padahal engine masih aktif (bot jalan, dashboard mati)
        null_active = [r for r in rows if r[4] == "DRIFT_NULL_panel"]
        if not null_active:
            print("WATCHDOG: tidak ada user dengan panel NULL saat engine aktif.")
            return 0
        lines = [f"- user_id={r[0]} session={r[1]} engine={r[3]}" for r in null_active]
        body = "\n".join(lines)
        warn = (f"[UMKM masa-aktif WATCHDOG] {ts}\n"
                f"{len(null_active)} user: panel NULL tapi engine masih aktif "
                f"(bot jalan, dashboard expired):\n{body}")
        print(warn)
        sent = notify_telegram(warn)
        print(f"WATCHDOG: notifikasi telegram {'terkirim' if sent else 'TIDAK terkirim (token/chat kosong)'}; exit=2")
        return 2

    if not args.apply:
        if drift:
            print(f"DRY-RUN: {drift} user akan dikoreksi (jalankan dengan --apply untuk menulis).")
            return 2
        print("DRY-RUN: tidak ada drift.")
        return 0

    if not updates:
        print("APPLY: tidak ada yang perlu dikoreksi.")
        return 0

    n = panel_apply(updates)
    print(f"APPLY: {n} baris panel diperbarui.")

    # verifikasi ulang
    panel2 = panel_rows()
    still = 0
    for u in panel2["users"]:
        if u.get("is_admin"):
            continue
        ses = u.get("merchant_session")
        eng = by_session.get(ses)
        if not eng or not eng.get("berlaku_sampai"):
            continue
        pdt = parse_dt(u.get("langganan_expires_at"))
        edt = parse_dt(eng.get("berlaku_sampai"))
        # drift = engine masih aktif (belum lewat) TAPI panel NULL/lebih pendek
        if edt is not None and edt > now and (pdt is None or pdt < edt - timedelta(seconds=1)):
            still += 1
    print(f"VERIFIKASI: {still} drift tersisa.")
    return 0 if still == 0 else 2


if __name__ == "__main__":
    sys.exit(main())