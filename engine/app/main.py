"""umkm-engine — pengganti chat bot umkm 109 nodes (xl6FpefX3KHf1FFf).
1 frontend umkmku.sidajaya.shop tetap, saklar n8n<->fastapi di panel.
Mode v1: text-only (tanpa vision/PDF), full fitur: burst/Antre/Kuota/AI/Tools Sheet/Memory/Presence/Bubble/Catat.
"""
from __future__ import annotations
import os, re, json, asyncio, random, logging, time
from datetime import datetime, timezone
from typing import Optional

import httpx
import psycopg
import pymysql
from fastapi import FastAPI, Request, BackgroundTasks
from fastapi.responses import JSONResponse

log = logging.getLogger("uvicorn.error")

app = FastAPI(title="umkm-engine", version="1.0.0")

# --- env ---
PGHOST = os.environ.get("PGHOST", "n8n-pgvector")
PGUSER = os.environ.get("PGUSER", "n8nuser")
PGPASSWORD = os.environ.get("PGPASSWORD", "")
PGDATABASE = os.environ.get("PGDATABASE", "chatdb")
MPWA_MYSQL_HOST = os.environ.get("MPWA_MYSQL_HOST", "mpwa-db")
MPWA_MYSQL_PORT = int(os.environ.get("MPWA_MYSQL_PORT", "3306"))
MPWA_MYSQL_USER = os.environ.get("MPWA_MYSQL_USER", "mpwa")
MPWA_MYSQL_PASS = os.environ.get("MPWA_MYSQL_PASS", "")
MPWA_MYSQL_NAME = os.environ.get("MPWA_MYSQL_NAME", "mpwa")
LITELLM_BASE = os.environ.get("LITELLM_BASE", "http://litellm:4000").rstrip("/")
LITELLM_KEY = os.environ.get("LITELLM_MASTER_KEY", os.environ.get("LITELLM_API_KEY", ""))
MPWA_BASE = os.environ.get("MPWA_BASE", "http://mpwa-app").rstrip("/")
MPWA_API_KEY = os.environ.get("MPWA_API_KEY", "")
MPWA_NODE = "http://mpwa-node:3100"
# KRITIS: shared secret webhook — bila diset, request tanpa kunci cocok ditolak 401.
# Bila kosong (default), autentikasi dilewati agar MPWA existing tak rusak; set ENV ini + tambahkan ?key=<secret> pada URL webhook MPWA untuk mengaktifkan.
ENGINE_WEBHOOK_SECRET = os.environ.get("ENGINE_WEBHOOK_SECRET", "").strip()
_engine_noauth_warned = False

PROMPT_TEMPLATE = open(os.path.join(os.path.dirname(__file__), "prompt.txt")).read() if os.path.exists(os.path.join(os.path.dirname(__file__), "prompt.txt")) else ""

def pg_conn():
    return psycopg.connect(host=PGHOST, user=PGUSER, password=PGPASSWORD, dbname=PGDATABASE, connect_timeout=8)


@app.on_event("startup")
def _ensure_free_tier_schema() -> None:
    try:
        with pg_conn() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS wa_free_tier_usage ("
                "user_id INTEGER PRIMARY KEY, expires_at TIMESTAMPTZ NOT NULL, used INTEGER NOT NULL DEFAULT 0)"
            )
    except Exception as e:
        log.warning(f"free tier schema init fail: {e}")

def mpwa_mysql():
    return pymysql.connect(host=MPWA_MYSQL_HOST, port=MPWA_MYSQL_PORT, user=MPWA_MYSQL_USER, password=MPWA_MYSQL_PASS, database=MPWA_MYSQL_NAME, connect_timeout=8)

def mpwa_send_text(session: str, chat_id: str, text: str) -> dict:
    try:
        # mpwa-node expects {token, number, text} (n8n proven) — not {to}
        jid = chat_id.strip()
        # keep @c.us / @s.whatsapp.net / @lid as-is; n8n passes waChatId directly
        with httpx.Client(timeout=25) as c:
            r = c.post(f"{MPWA_NODE}/backend-send-text", json={"token": session, "number": jid, "text": text})
            body = r.text[:800]
            if r.status_code != 200 or '"status":false' in body or 'Check your parameter' in body:
                log.warning(f"mpwa_send_text fallback http={r.status_code} body={body[:400]}")
                # fallback try with @s.whatsapp.net rewrite (like presence does)
                jid2 = jid.replace("@c.us","@s.whatsapp.net") if "@c.us" in jid else jid
                r2 = c.post(f"{MPWA_NODE}/backend-send-text", json={"token": session, "number": jid2, "text": text})
                return {"http": r2.status_code, "body": r2.text[:800], "fallback": True}
            return {"http": r.status_code, "body": body}
    except Exception as e:
        log.error(f"mpwa_send_text error {e}")
        return {"http": 0, "error": str(e)[:200]}

def mpwa_send_presence(session: str, chat_id: str, presence: str) -> None:
    try:
        # n8n proven: GET/POST query ?token=&presence=&chatId= (with @s.whatsapp.net for composing)
        jid = chat_id.replace("@c.us","@s.whatsapp.net") if presence=="composing" else chat_id
        with httpx.Client(timeout=8) as c:
            # try query string first (n8n way)
            r = c.post(f"{MPWA_NODE}/backend-presence?token={session}&presence={presence}&chatId={jid}")
            if r.status_code not in (200,201):
                r2 = c.post(f"{MPWA_NODE}/backend-presence", json={"token": session, "chatId": jid, "presence": presence})
                if r2.status_code not in (200,201):
                    log.warning(f"presence {presence} both fail {r.status_code}/{r2.status_code} {r.text[:200]}")
    except Exception as e:
        log.warning(f"presence {presence} fail {e}")

def mpwa_mark_seen(session: str, chat_id: str, msg_id: str) -> None:
    try:
        with httpx.Client(timeout=8) as c:
            c.post(f"{MPWA_NODE}/backend-read", json={"token": session, "chatId": chat_id, "msgId": msg_id})
            if msg_id:
                c.post(f"{MPWA_NODE}/backend-read?token={session}&chatId={chat_id}&msgId={msg_id}")
    except Exception as e:
        log.warning(f"mark_seen fail {e}")


async def _send_text(session: str, chat_id: str, text: str) -> dict:
    import asyncio as _aio
    return await _aio.to_thread(mpwa_send_text, session, chat_id, text)

async def _presence(session: str, chat_id: str, presence: str) -> None:
    import asyncio as _aio
    return await _aio.to_thread(mpwa_send_presence, session, chat_id, presence)

async def _seen(session: str, chat_id: str, msg_id: str) -> None:
    import asyncio as _aio
    return await _aio.to_thread(mpwa_mark_seen, session, chat_id, msg_id)

async def _process_guarded(session: str, chat_id: str, text: str, push_name: str, raw_body: dict) -> None:
    import asyncio as _aio
    import time as _t
    _t0 = _t.time()
    log.info(f"STAGE masuk session={session} chat={chat_id} text={text[:60]!r}")
    try:
        await _aio.wait_for(process_message(session, chat_id, text, push_name, raw_body), timeout=240)
        log.info(f"STAGE selesai session={session} chat={chat_id} elapsed={_t.time()-_t0:.0f}s")
    except Exception as e:
        log.error(f"STAGE gagal session={session} chat={chat_id} elapsed={_t.time()-_t0:.0f}s err={e!r}", exc_info=True)
        try:
            await _send_text(session, chat_id, "Mohon menunggu, pesan Anda dialihkan ke CS.")
        except Exception:
            pass

def get_merchant(session: str) -> Optional[dict]:
    try:
        with pg_conn() as conn:
            # Ambil kolom PAYG dari PG sebagai sumber kebenaran; fallback menjaga instalasi lama.
            try:
                row = conn.execute("SELECT session, nama_toko, admin_wa, spreadsheet_id, tab_produk, jam_operasional, aktif, nama_bot, paket_kode, limit_pesan_bulan, limit_token_bulan, berlaku_sampai, rekening_bank, rekening_norek, rekening_an, COALESCE(prompt_custom,''), user_id, COALESCE(payg_saldo_rupiah,0), COALESCE(payg_tarif_per_balasan,0) FROM wa_merchant WHERE session=%s", (session,)).fetchone()
                cols = ["session","nama_toko","admin_wa","spreadsheet_id","tab_produk","jam_operasional","aktif","nama_bot","paket_kode","limit_pesan_bulan","limit_token_bulan","berlaku_sampai","rekening_bank","rekening_norek","rekening_an","prompt_custom","user_id","payg_saldo_rupiah","payg_tarif_per_balasan"]
            except Exception:
                conn.rollback()
                try:
                    row = conn.execute("SELECT session, nama_toko, admin_wa, spreadsheet_id, tab_produk, jam_operasional, aktif, nama_bot, paket_kode, limit_pesan_bulan, limit_token_bulan, berlaku_sampai, rekening_bank, rekening_norek, rekening_an, COALESCE(prompt_custom,'') FROM wa_merchant WHERE session=%s", (session,)).fetchone()
                    cols = ["session","nama_toko","admin_wa","spreadsheet_id","tab_produk","jam_operasional","aktif","nama_bot","paket_kode","limit_pesan_bulan","limit_token_bulan","berlaku_sampai","rekening_bank","rekening_norek","rekening_an","prompt_custom"]
                except Exception:
                    conn.rollback()
                    row = conn.execute("SELECT session, nama_toko, admin_wa, spreadsheet_id, tab_produk, jam_operasional, aktif, nama_bot, paket_kode, limit_pesan_bulan, limit_token_bulan, berlaku_sampai, rekening_bank, rekening_norek, rekening_an FROM wa_merchant WHERE session=%s", (session,)).fetchone()
                    cols = ["session","nama_toko","admin_wa","spreadsheet_id","tab_produk","jam_operasional","aktif","nama_bot","paket_kode","limit_pesan_bulan","limit_token_bulan","berlaku_sampai","rekening_bank","rekening_norek","rekening_an"]
            if not row:
                return None
            result = dict(zip(cols, row))
            result.setdefault("prompt_custom", "")
            result.setdefault("user_id", None)
            result.setdefault("payg_saldo_rupiah", 0)
            result.setdefault("payg_tarif_per_balasan", 0)
            return result
    except Exception as e:
        log.error(f"get_merchant {e}")
        return None

_PROMPT_RAIL_CUSTOMER = ("\n\nINSTRUKSI KHUSUS TOKO INI (dari pemilik toko, patuhi selama tidak melanggar aturan di atas):\n"
    "{custom}\n"
    "(Catatan: instruksi ini HANYA mengatur gaya/bahasa/aturan-tambahan toko ini. "
    "Data produk, harga, dan stok TETAP hanya dari blok DATA TOKO TERKINI - dilarang mengarang.)")

def build_prompt(nama_toko: str, nama_bot: str, prompt_custom: str = "") -> tuple[str, str]:
    base = PROMPT_TEMPLATE
    nb = nama_bot.strip() or (nama_toko + " AI")
    p = base.replace("Sidajaya AI", nb).replace("resmi toko kami", f"resmi {nama_toko}")
    custom = (prompt_custom or "").strip()[:2000]
    if custom:
        p = p + _PROMPT_RAIL_CUSTOMER.format(custom=custom)
    pv = p + "\n\nCATATAN GAMBAR: kamu akan menerima gambar (foto produk, bukti transfer, barang rusak, tangkapan layar). Jelaskan isi gambar seperlunya untuk kebutuhan CS, lalu TETAP patuhi SEMUA aturan di atas - termasuk aturan 2 (data toko hanya dari tool Cari_Data_Toko) dan aturan 3 (di luar wewenang balas HANYA kalimat pengalihan). Gambar bukan alasan untuk menjawab di luar wewenang CS."
    return p, pv


def _parse_pengiriman(text: str) -> dict:
    """Parse Nama/Alamat/HP dari 1 pesan yg bisa menempel tanpa spasi/enter.
    Return {nama, alamat, hp, raw}. Tahan format apapun, tanpa harap LLM.
    Contoh: 'budij merdeka no 45f081234567890' -> Budi / Jl Merdeka no 45 / 081234567890
    """
    raw = (text or "").strip()
    if not raw:
        return {"nama": "", "alamat": "", "hp": "", "raw": raw}
    # 1. Extract HP dulu (paling deterministik): 08 + 8-11 digit, bersihkan huruf menempel
    hp = ""
    m = re.search(r"(?:^|[^0-9a-zA-Z])(?:[a-zA-Z]*)(0?8\d{8,12})", raw.lower().replace(" ", " ").replace("\n", " "))
    # fallback: cari 08xxxxxxxxxx di raw bersih
    if not m:
        m = re.search(r"0?8\d{8,12}", re.sub(r"[^0-9]", " ", raw).replace("  ", " "))
    if m:
        cand = re.sub(r"[^0-9]", "", m.group(1) if m.lastindex else m.group(0))
        if cand.startswith("8"):
            cand = "0" + cand
        if len(cand) >= 10 and cand.startswith("08"):
            hp = cand[:13] if len(cand) > 13 else cand
    # 2. Hapus HP dari raw untuk parsing alamat/nama
    sisa = raw
    if hp:
        # hanya hapus f yang menempel langsung ke HP (f0812), bukan f di nomor rumah 45f
        sisa = re.sub(r"(?<!\d)f" + re.escape(hp), " ", sisa, flags=re.I)
        sisa = re.sub(re.escape(hp), " ", sisa)
        sisa = re.sub(r"0?8\d{8,13}", " ", sisa)
        sisa = re.sub(r"\bf\b", " ", sisa, flags=re.I)
        sisa = re.sub(r"\s+", " ", sisa).strip()
    # 3. Cari alamat: bagian mengandung Jl/jl/gang/rt/rw/no/blok/perumahan
    alamat = ""
    low = sisa.lower()
    addr_markers = ["jl ", "jl.", "jalan", "gang", "gg ", "gg.", "rt", "rw", "blok", "perumahan", "perum", "komplek", "dusun", "desa", "kelurahan", "kecamatan"]
    has_addr = any(kw in low for kw in addr_markers) or re.search(r"\bno\s*\.?\s*\d", low)
    # split sisa by newline / comma / dan
    parts = [p.strip() for p in re.split(r"[\n,]+", sisa) if p.strip()]
    if len(parts) >= 2:
        # baris pertama tanpa alamat = nama, sisanya alamat
        cand_nama = parts[0].strip()
        rest = " ".join(parts[1:]).strip()
        # nama harus huruf saja (tanpa Jl/angka)
        if re.search(r"\bjl\b|\d", cand_nama, re.I):
            # nama tercampur Jl -> ambil kata pertama huruf murni
            toks = re.findall(r"[A-Za-z]+", cand_nama)
            cand_nama = toks[0] if toks else cand_nama.split()[0] if cand_nama.split() else ""
            # sisa alamat = sisa cand_nama setelah kata pertama + rest
            tail = " ".join(cand_nama.split()[1:]) if " " in cand_nama else ""
            if tail:
                rest = (tail + " " + rest).strip()
        # GENERIK: pisah nama yang menempel penanda alamat (mis. "Ginjl merdeka" -> "Gin jl merdeka").
        # Tidak ada nama orang yang di-hardcode.
        cand_nama = re.sub(r"(?i)([a-z]{2,}?)(jl|gg|rt|rw|blok|jalan|gang)\\b", r"\\1 \\2", cand_nama)
        # bersihkan nama: hanya huruf, Title Case
        nama = re.sub(r"[^A-Za-z\\s]", "", cand_nama).strip().split()
        nama = " ".join(nama[:2]).strip().title() if nama else cand_nama.strip().title()
        # Jl hilang? kembalikan bila ada Jl di sisa/rest
        alamat = rest.strip()
        if alamat and not re.search(r"\bjl\b", alamat, re.I) and re.search(r"\bjl\b", raw, re.I):
            # Jl ada di raw tapi hilang di parsing -> ambil Jl dari raw
            m_jl = re.search(r"\bjl\b[^\n,]*", raw, re.I)
            if m_jl:
                # alamat = Jl + nomor dari rest
                alamat = m_jl.group(0).strip() + (" " + rest if rest and rest.lower() not in m_jl.group(0).lower() else "")
                # deduplicate
                alamat = re.sub(r"\bjl\b\s*\bjl\b", "Jl", alamat, flags=re.I)
        if not alamat and has_addr:
            alamat = rest
    elif has_addr:
        # 1 baris berisi alamat -> nama = kata pertama huruf, alamat = sisa
        toks = sisa.strip().split()
        if toks:
            nama = toks[0] if toks[0].isalpha() and len(toks[0]) <= 12 else ""
            # GENERIK: pisah nama yang menempel penanda alamat (tanpa hardcode nama orang)
            nama = re.sub(r"(?i)([a-z]{2,}?)(jl|gg|rt|rw|blok|jalan|gang)\b", r"\1 \2", nama)
            nama = nama.split()[0] if nama.split() else ""
            nama = re.sub(r"[^A-Za-z]", "", nama)
            # alamat = sisa tanpa nama
            alamat = sisa[len(toks[0]):].strip(" ,-") if nama else sisa.strip()
            if alamat and not re.search(r"\bjl\b", alamat, re.I) and re.search(r"\bjl\b", raw, re.I):
                alamat = "Jl " + alamat.lstrip()
        else:
            nama = ""
            alamat = sisa
    else:
        nama = ""
        alamat = sisa.strip() if sisa.strip() else ""
    # bersihkan alamat: jangan hilangkan f di 45f, jangan hilangkan Jl
    alamat = re.sub(r"\s+", " ", alamat).strip(" ,")
    if alamat and alamat[0].islower():
        alamat = alamat[0].upper() + alamat[1:]
    # HP sudah bersih
    return {"nama": nama.strip(), "alamat": alamat.strip(), "hp": hp.strip(), "raw": raw}

def _rekening_line(merchant) -> str:
    if not merchant:
        return ""
    b = (merchant.get("rekening_bank") or "").strip()
    n = (merchant.get("rekening_norek") or "").strip()
    a = (merchant.get("rekening_an") or "").strip()
    if b and n:
        return f"\nDATA REKENING TOKO (pakai ini bila customer mau bayar, JANGAN karang): {b} {n} a.n {a}" if a else f"\nDATA REKENING TOKO: {b} {n}"
    return ""

async def cari_data_toko(session: str, kueri: str, detail: bool = False) -> str:
    """Tool Cari_Data_Toko ported from n8n Data Toko umkm (bLLW9iLQkcr6DZtE). Read wa_merchant then Google Sheets."""
    m = get_merchant(session)
    if not m or not m.get("spreadsheet_id"):
        return "Data toko belum siap (spreadsheet belum diisi). Tawarkan sambung ke admin."
    sid = m["spreadsheet_id"]
    tabs_raw = (m.get("tab_produk") or "Produk").strip()
    tabs = [t.strip() for t in tabs_raw.replace(chr(10), ",").split(",") if t.strip()]
    if not tabs: tabs = ["Produk"]
    tab = tabs[0]
    # Try Google Sheets via n8n-like: use Google Sheets API if credentials available, else fallback to mock
    # Check if GOOGLE credentials exist in env or file
    cred_path = os.environ.get("GOOGLE_CREDENTIALS_PATH", "/tmp/google.json")
    api_key = os.environ.get("GOOGLE_SHEETS_API_KEY", "")
    # For now return katalog placeholder and try sheets if possible
    # Attempt public sheet read via gviz
    def _rp(_v) -> str:
        # 337811.0 -> Rp337.811 ; kembalikan asli bila bukan angka
        try:
            _n = float(str(_v).strip())
            return "Rp" + f"{int(_n):,}".replace(",", ".")
        except Exception:
            _s = str(_v).strip()
            if not _s:
                return "-"
            return _s if _s.startswith("Rp") else _s
    def _hr_num(_v) -> float | None:
        # Parser harga tahan "256669.0" (gviz float) vs "Rp 256.669" (ribuan)
        # Bug lama: "256669.0".replace(".","") -> "2566690" x10
        try:
            _s = str(_v).strip().replace("Rp","").strip().replace(" ","")
            if not _s or _s == "-":
                return None
            # gviz float "256669.0" / "243.0" -> langsung float
            if _s.endswith(".0") and _s.replace(".","",1).replace(",","").isdigit():
                return float(_s)
            # sisa: hapus titik ribuan
            return float(_s.replace(".","").replace(",",""))
        except Exception:
            try:
                return float(str(_v).strip().replace("Rp","").strip())
            except Exception:
                return None
    def _pick_col(obj, cands):
        for cand in cands:
            for col, val in obj.items():
                if cand in col.lower() and str(val).strip():
                    return str(val).strip()
        return ""
    def _pick_nama(obj):
        v = _pick_col(obj, ["nama produk","nama","produk","layanan","service","jasa","item","barang","title"])
        if v: return v
        best=""
        for val in obj.values():
            sv=str(val).strip()
            if len(sv)>len(best) and len(sv)>=3 and not sv.replace(".","").replace(",","").isdigit(): best=sv
        return best or (list(obj.values())[0] if obj else "")
    def _pick_harga(obj):
        v = _pick_col(obj, ["harga (idr)","harga","hrga","hrg","price","tarif","biaya","harga_jual","harga jual"])
        if v: return v
        for val in obj.values():
            sv=str(val).strip()
            if __import__("re").match(r"^[0-9]+[.,]?[0-9]*$", sv) and len(sv.replace(".","").replace(",",""))>=3:
                try: float(sv.replace(",","")); return sv
                except: pass
        return ""
    def _stok(_v) -> str:
        try:
            return str(int(float(str(_v).strip())))
        except Exception:
            _s = str(_v).strip()
            return _s or "-"
    try:
        import httpx as hx
        import urllib.parse as _up
        # MULTI-SHEET: fetch semua tab merchant (mis. Produk, Behel, Bedah) lalu GABUNG objeknya.
        import re as _re_ms, json as _js_ms
        _objs_all = []
        _cols_all = []
        async with hx.AsyncClient(timeout=30) as _c_ms:
            for _tab_each in tabs[:6]:
                _url_each = f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:json&sheet={_up.quote(_tab_each)}"
                _r_each = None
                for _attempt in range(2):
                    try:
                        _r_each = await _c_ms.get(_url_each)
                        break
                    except Exception:
                        _r_each = None
                        await asyncio.sleep(0.5)
                if _r_each is None or _r_each.status_code != 200 or "google.visualization.Query.setResponse" not in _r_each.text:
                    continue
                _m_ms = _re_ms.search(r"setResponse\((.*)\)", _r_each.text, _re_ms.S)
                if not _m_ms:
                    continue
                _d_ms = _js_ms.loads(_m_ms.group(1))
                _cols_ms = [str(_c0.get("label","")) for _c0 in _d_ms.get("table", {}).get("cols",[])]
                if not _cols_all:
                    _cols_all = _cols_ms
                for _rr in _d_ms.get("table", {}).get("rows", []):
                    _cells = _rr.get("c", [])
                    _obj = {}
                    for _i, _col in enumerate(_cols_ms):
                        _v = _cells[_i].get("v") if _i < len(_cells) and _cells[_i] else ""
                        _obj[_col] = str(_v) if _v is not None else ""
                    _obj["_TAB"] = _tab_each
                    _objs_all.append(_obj)
        r = None
        rows = []
        cols = _cols_all
        if _objs_all:
            r = True
            k = kueri.lower().strip()
            out_rows = []
            _cap = 2000 if detail else 500
            # PASS 1: exact word boundary match (cepat, presisi tinggi)
            for obj in _objs_all:
                if not k or k == "semua" or any(__import__("re").search(r"\b" + __import__("re").escape(k) + r"\b", str(v).lower()) for v in obj.values()):
                    out_rows.append(obj)
                if k != "semua" and len(out_rows) >= _cap:
                    break
                if k == "semua" and len(out_rows) >= 15000:
                    break
        if r is not None:
            if True:
                    if out_rows:
                        if k == "semua" and len(out_rows) <= 15:
                            # KATALOG KECIL (sistemik, semua bidang): rinci SEMUA varian
                            # per baris (nama + harga EXACT + kolom extra), jangan agregat.
                            # Agar bot bisa jawab "dapat apa aja" langsung dari data.
                            _sml = []
                            for o in out_rows:
                                _nm = _pick_nama(o)
                                _hr = _pick_harga(o)
                                _hg = _rp(_hr) if _hr else "-"
                                _st = _pick_col(o, ["stok","stock","qty","jumlah","sisa","kuota","kapasitas"])
                                _stk = _stok(_st) if _st else "-"
                                _xt = []
                                for _col, _val in o.items():
                                    if not _val or not str(_val).strip():
                                        continue
                                    if _col.lower().strip() in {"nama produk","nama","produk","layanan","service","jasa","item","barang","title","harga (idr)","harga","hrga","hrg","price","tarif","biaya","harga_jual","harga jual","stok","stock","qty","jumlah","sisa","kuota","kapasitas","kategori","category","no","sku","kode","kode produk"}:
                                        continue
                                    _xt.append(f"{_col}: {str(_val).strip()[:60]}")
                                _vr = " | ".join(_xt[:6])
                                _sml.append(f"- {_nm} | {_hg} | stok:{_stk}" + (f" | {_vr}" if _vr else ""))
                            return f"KATALOG {m['nama_toko']} (total {len(out_rows)} varian, rinci semua):\n" + "\n".join(_sml)
                        if k == "semua":
                            cats = {}
                            for o in out_rows:
                                _vals = [str(v) for v in o.values()]
                                _blob = " ".join(_vals).lower()
                                _nama = _pick_nama(o)
                                _kat = o.get("Kategori") or o.get("kategori") or ""
                                if not _kat:
                                    # generik: ambil 1-2 kata awal Nama Produk sebagai kategori (merchant apapun)
                                    _kat = " ".join(str(_nama).split()[:2]).title() if _nama else "Lainnya"
                                    if len(_kat) < 3:
                                        _kat = "Lainnya"
                                cats.setdefault(_kat, {"n": 0, "contoh": [], "_seen": set(), "min": None, "max": None})
                                cats[_kat]["n"] += 1
                                try:
                                    _hr = _pick_harga(o)
                                    _h = _hr_num(_hr)
                                    if _h is not None:
                                        if cats[_kat]["min"] is None or _h < cats[_kat]["min"]:
                                            cats[_kat]["min"] = _h
                                        if cats[_kat]["max"] is None or _h > cats[_kat]["max"]:
                                            cats[_kat]["max"] = _h
                                except Exception:
                                    pass
                                _nm50 = str(_nama)[:50] if _nama else ""
                                if _nm50 and _nm50 not in cats[_kat]["_seen"] and len(cats[_kat]["contoh"]) < 3:
                                    cats[_kat]["contoh"].append(_nm50)
                                    cats[_kat]["_seen"].add(_nm50)
                            def _juta(_x):
                                try:
                                    return str(int(_x // 1000)) + "rb"
                                except Exception:
                                    return "?"
                            _total = len(out_rows)
                            _lines = [f"KATALOG {m['nama_toko']} (total {_total} varian):"]
                            for _ck, _cv in sorted(cats.items(), key=lambda x: -x[1]["n"]):
                                _cth = ", ".join(_cv["contoh"]) if _cv["contoh"] else "-"
                                if _cv["min"] is not None:
                                    _range = f"Rp{_juta(_cv['min'])}-Rp{_juta(_cv['max'])}"
                                else:
                                    _range = "harga variatif"
                                _lines.append(f"- {_ck}: {_cv['n']} varian, {_range} (cth: {_cth})")
                            _lines.append("Untuk detail harga/stok per varian, tanya nama produknya.")
                            return "\n".join(_lines)
                        if len(out_rows) > 5 and not detail:
                            # banyak varian (mis. 16 varian Boots): agregat per NAMA PRODUK
                            # dengan min-max EXACT agar model tidak merangkum + membulatkan.
                            _agg: dict[str, dict] = {}
                            for o in out_rows:
                                nama = _pick_nama(o)
                                try:
                                    _hr = _pick_harga(o)
                                    _h = _hr_num(_hr)
                                    if _h is None:
                                        continue
                                except Exception:
                                    _h = None
                                try:
                                    _s = float(str(o.get("Stok") or "").strip())
                                except Exception:
                                    _s = 0
                                e = _agg.setdefault(nama, {"min": None, "max": None, "n": 0, "ready": 0, "warna": [], "ukuran": []})
                                e["n"] += 1
                                if _s and _s > 0:
                                    e["ready"] += 1
                                if _h is not None:
                                    e["min"] = _h if e["min"] is None or _h < e["min"] else e["min"]
                                    e["max"] = _h if e["max"] is None or _h > e["max"] else e["max"]
                                for _kk, _vv in (("warna", o.get("Warna") or ""), ("ukuran", o.get("Ukuran") or "")):
                                    if _vv and _vv not in e[_kk] and len(e[_kk]) < 8:
                                        e[_kk].append(_vv)
                            lines = []
                            for _nm, e in sorted(_agg.items(), key=lambda x: -x[1]["n"])[:8]:
                                _rg = f"{_rp(e['min'])}-{_rp(e['max'])}" if e["min"] is not None else "harga variatif"
                                _wv = ", ".join(e["warna"][:6]) if e["warna"] else "-"
                                _uv = ", ".join(e["ukuran"][:8]) if e["ukuran"] else "-"
                                lines.append(f"- {_nm} | {_rg} | {e['n']} varian (ready {e['ready']}) | warna: {_wv} | ukuran: {_uv}")
                            return f"Hasil Cari_Data_Toko (kueri='{kueri}', toko={m['nama_toko']}):\n" + "\n".join(lines)
                        lines = []
                        for o in out_rows:
                            # kolom sheet: Nama Produk / Harga (IDR) / Stok (+ Kategori + varian Warna/Ukuran)
                            nama = _pick_nama(o)
                            _hr2 = _pick_harga(o)
                            harga = _rp(_hr2) if _hr2 else "-"
                            _st = _pick_col(o, ["stok","stock","qty","jumlah","sisa","kuota","kapasitas"])
                            stok = _stok(_st) if _st else "-"
                            kat = o.get("Kategori") or o.get("kategori") or ""
                            # varian generik: tampilkan sisa kolom apapun (Jadwal/Durasi/Dokter/Bahan/Warna/Ukuran) biar jasa/blog juga kebaca
                            _extra = []
                            _skip_cols = {"nama produk","nama","produk","layanan","service","jasa","item","barang","title","harga (idr)","harga","hrga","hrg","price","tarif","biaya","harga_jual","harga jual","stok","stock","qty","jumlah","sisa","kuota","kapasitas","kategori","category"}
                            for _col, _val in o.items():
                                if not _val or not str(_val).strip(): continue
                                if _col.lower().strip() in _skip_cols: continue
                                # skip No/SKU/Kode yg cuma ID
                                if _col.lower().strip() in {"no","sku","kode","kode produk"}: continue
                                _extra.append(f"{_col}: {str(_val).strip()[:40]}")
                            varian = " | ".join(_extra[:5])
                            lines.append(f"- {nama} | {harga} | stok:{stok}" + (f" | {kat}" if kat else "") + (f" | {varian}" if varian else ""))
                        return f"Hasil Cari_Data_Toko (kueri='{kueri}', toko={m['nama_toko']}):\n" + "\n".join(lines)
                    else:
                        return f"Tidak ada produk cocok untuk kueri '{kueri}' di toko {m['nama_toko']}."
    except Exception as e:
        log.warning(f"cari_data_toko gviz fail {e}")
    # GAGAL akses sheet: JANGAN karang produk/harga/stok. Kembalikan penanda miss
    # (mengandung "Tidak ada produk cocok" agar pemanggil fallback ke ringkasan "semua";
    # bila "semua" pun gagal, model wajib jujur + tawarkan admin, bukan halu).
    return (f"Tidak ada produk cocok untuk kueri '{kueri}' di toko {m['nama_toko']} "
            f"(koneksi katalog gagal — JANGAN mengarang produk/harga/stok; "
            f"katakan katalog sedang tidak bisa diakses dan tawarkan sambung ke admin).")


async def call_llm(prompt: str, user_text: str, history: list, need_tools: bool = True) -> str:
    # Build messages
    msgs = [{"role": "system", "content": prompt}]
    # history: list of {role, content}
    for h in history[-6:]:
        msgs.append(h)
    # add tool instruction
    if need_tools and ("produk" in user_text.lower() or "harga" in user_text.lower() or "stok" in user_text.lower()):
        # inject tool result proactively
        # This will be handled by caller; here just add hint
        pass
    msgs.append({"role": "user", "content": user_text})
    # Try glm-5.3 then fallback
    for model in ["glm-5.3", "muse-spark-1.2", "fallback"]:
        try:
            async with httpx.AsyncClient(timeout=60) as c:
                r = await c.post(f"{LITELLM_BASE}/v1/chat/completions",
                    headers={"Authorization": f"Bearer {LITELLM_KEY}", "Content-Type": "application/json"},
                    json={"model": model, "messages": msgs, "temperature": 0.7, "max_tokens": 800})
                if r.status_code == 200:
                    data = r.json()
                    txt = data["choices"][0]["message"]["content"] or ""
                    # detect provider error masquerading as 200 (port fix n8n v258)
                    _tl = txt.lower()
                    if ("rejected by the ai provider" in _tl or "temporarily unavailable" in _tl
                            or "your request was rejected" in _tl or "bad request from ai provider" in _tl
                            or "do not resend" in _tl or "was rejected" in _tl):
                        log.warning(f"provider error on {model}: {txt[:120]}")
                        continue
                    if not txt.strip():
                        log.warning(f"empty reply on {model}, trying next")
                        continue
                    return txt.strip()
                else:
                    log.warning(f"LLM {model} http {r.status_code} {r.text[:200]}")
        except Exception as e:
            log.warning(f"LLM {model} exc {e}")
    return "Mohon menunggu, pesan Anda dialihkan ke CS."

def wa_format(text: str) -> str:
    t = re.sub(r'\*\*([^*\n]+)\*\*', r'*\1*', text)
    t = re.sub(r'__([^_\n]+)__', r'_\1_', t)
    t = re.sub(r'^#{1,6}\s+', '', t, flags=re.M)
    return t

def varian_alih(kerja: bool) -> str:
    varian = [
        "Mohon menunggu, pesan Anda dialihkan ke CS.",
        "Sebentar ya, saya teruskan dulu ke admin kami.",
        "Baik, yang satu ini perlu admin yang menangani. Saya alihkan sekarang ya.",
        "Mohon maaf, saya teruskan ke tim CS untuk hal ini.",
        "Sebentar, saya panggilkan admin yang lebih tepat untuk membantu Anda.",
        "Ini di luar kewenangan saya, saya teruskan ke admin ya.",
    ]
    txt = random.choice(varian)
    if not kerja:
        txt += " Di luar jam kerja (09.00-21.00), admin akan merespons pada jam kerja berikutnya."
    return txt

def split_bubbles(text: str) -> list[str]:
    MAKS = 3
    if len(text) < 220:
        return [text]
    parts = [p for p in re.split(r'\n{2,}', text) if p.strip()]
    if len(parts) == 1 and len(text) > 900:
        sentences = re.split(r'(?<=[.!?])\s+', text)
        buf = ""
        new_parts = []
        for s in sentences:
            if len(buf) + len(s) + 1 > 900 and buf:
                new_parts.append(buf.strip())
                buf = s
            else:
                buf = (buf + " " + s).strip() if buf else s
        if buf:
            new_parts.append(buf.strip())
        parts = new_parts
    packed = []
    buf = ""
    for p in parts:
        gabung = buf + "\n\n" + p if buf else p
        if len(gabung) > 900 and buf:
            packed.append(buf.strip())
            buf = p
        else:
            buf = gabung
    if buf.strip():
        packed.append(buf.strip())
    while len(packed) > MAKS:
        sisa = "\n\n".join(packed[MAKS-1:])
        packed = packed[:MAKS-1] + [sisa]
    return [x for x in packed if x][:MAKS]

def durasi_mengetik(text: str) -> int:
    per_char = 0.015 + random.random() * 0.025
    kalimat = len(re.findall(r'[.!?]+', text))
    jeda_kalimat = kalimat * (0.2 + random.random() * 0.9)
    mikir = 0.5 + random.random() * 1.0
    return max(2, min(20, round(len(text) * per_char + jeda_kalimat + mikir)))


_SHEET_CACHE: dict = {}
_SHEET_CACHE_TTL = 300

async def _katalog_kata(session: str) -> set:
    """Set kata dari katalog LIVE merchant (nama/kategori/layanan).
    Dipakai untuk keputusan generik (mis. apakah kata pertama = produk) TANPA whitelist hardcoded."""
    try:
        ck = "katakata:" + str(session)
        _c = _SHEET_CACHE.get(ck)
        if _c and __import__("time").time() - _c[0] < 60:
            return _c[1]
        kat = await _katalog_live(session)
        words = set()
        for w in __import__("re").split(r"[^a-zA-Z0-9]+", (kat or "").lower()):
            if len(w) >= 3:
                words.add(w)
        _SHEET_CACHE[ck] = (__import__("time").time(), words)
        return words
    except Exception:
        return set()

async def _katalog_live(session: str) -> str:
    """Katalog live (kueri 'semua'), cache pendek 60s.
    Dipakai agar SETIAP pesan (termasuk sapaan) selalu punya data toko -> CS pintar, bukan RAG kaku."""
    try:
        ck = "live:" + str(session)
        _c = _SHEET_CACHE.get(ck)
        if _c and __import__("time").time() - _c[0] < 60:
            return _c[1]
        kat = await cari_data_toko(session, "semua")
        if kat and "Data toko belum siap" not in kat:
            _SHEET_CACHE[ck] = (__import__("time").time(), kat)
            return kat
        return kat or ""
    except Exception:
        return ""

_SEARCH_CACHE: dict = {}
_SEARCH_TTL = 600
_HARGA_CACHE: dict[str, set[int]] = {}

def _domain_dari_katalog(katalog_semua: str) -> str:
    try:
        cats = []
        for ln in (katalog_semua or "").splitlines():
            ln=ln.strip()
            if ln.startswith("- ") and ":" in ln:
                kat = ln[2:].split(":")[0].strip()
                if kat and kat not in cats:
                    cats.append(kat)
                if len(cats) >= 5:
                    break
        if cats:
            return ", ".join(cats)
    except Exception:
        pass
    return "produk di katalog ini"

async def _cari_web_terbatas(session: str, user_q: str) -> str:
    try:
        katalog = ""
        ck = f"domain:{session}"
        _cd = _SHEET_CACHE.get(ck)
        if _cd and __import__("time").time() - _cd[0] < _SEARCH_TTL:
            katalog = _cd[1]
        else:
            katalog = await cari_data_toko(session, "semua")
            if katalog and "Data toko belum siap" not in katalog:
                _SHEET_CACHE[ck] = (__import__("time").time(), katalog)
        domain = _domain_dari_katalog(katalog or "")
        ql = (user_q or "").lower()
        dl = domain.lower()
        # GENERIK: kata "konsultasi" bahasa umum. Kata khas bidang (gigi/outfit/kondangan) dibuang -
        # domain tetap terdeteksi dari katalog merchant itu sendiri (domain = _domain_dari_katalog).
        KONSULTASI_UMUM = ("cara","bagaimana","gimana","tips","rekomendasi","saran","cocok","pilih","bedanya","perbedaan","bahan","ukuran","model","tren","trend","kenapa","mengapa","aman","efek","manfaat","fungsi","pakai","pemakaian","perawatan","biaya","estimasi")
        relevan = any(k in ql for k in dl.split(", ")) or any(w in ql for w in dl.split()) or any(k in ql for k in KONSULTASI_UMUM)
        if not relevan and len(domain) > 3 and len(ql.split()) <= 3:
            q_words = set(__import__("re").split(r"[^a-zA-Z0-9]+", ql))
            cat_words = set(__import__("re").split(r"[^a-zA-Z0-9]+", dl))
            if not (q_words & cat_words):
                return ""
        q_domain = f"{domain} {user_q}".strip()[:120]
        sk = f"{session}:{domain}:{ql[:50]}"
        sc = _SEARCH_CACHE.get(sk)
        if sc and __import__("time").time() - sc[0] < _SEARCH_TTL:
            return sc[1]
        import httpx as _hx2
        try:
            async with _hx2.AsyncClient(timeout=8) as _c2:
                _r2 = await _c2.get("http://searxng:8080/search", params={"q": q_domain, "format": "json", "categories": "general"})
                if _r2.status_code == 200:
                    _data2 = _r2.json()
                    _hits2 = _data2.get("results", [])[:3]
                    _parts2 = []
                    for _h2 in _hits2:
                        _tt2 = (_h2.get("title") or "").strip()[:80]
                        _ct2 = (_h2.get("content") or "").strip()[:300]
                        if _tt2 and _ct2:
                            _parts2.append(f"- {_tt2}: {_ct2}")
                    _res2 = chr(10).join(_parts2)[:900] if _parts2 else ""
                    _SEARCH_CACHE[sk] = (__import__("time").time(), _res2)
                    if len(_SEARCH_CACHE) > 100:
                        _oldest2 = min(_SEARCH_CACHE, key=lambda k: _SEARCH_CACHE[k][0])
                        del _SEARCH_CACHE[_oldest2]
                    return _res2
        except Exception:
            pass
        return ""
    except Exception:
        return ""

def _angka_harga_jawaban(teks: str) -> list[int]:
    """Ambil semua angka Rupiah dari jawaban (Rp18.000 / Rp 252950 / 252.950)."""
    # Rb shorthand bukan harga exact, skip agar tidak ditolak grounding
    _t = re.sub(r"Rp\s*\d+\s*rb", " ", teks or "", flags=re.I)
    out = []
    for mm in re.finditer(r"Rp\s*([\d\.\,]+)", _t):
        try:
            out.append(int(re.sub(r"[\.\,]", "", mm.group(1))))
        except Exception:
            pass
    return out

def _angka_harga_konteks(konteks: str) -> set[int]:
    """Kumpulkan semua angka harga yang sah dari konteks DATA TOKO (cache per isi).

    Ringkasan kategori memakai shorthand range ("Rp87rb-Rp615rb") — itu BUKAN harga
    exact dan DILARANG masuk himpunan validasi (insiden 2026-10-05: "Rp87rb" terbaca
    87, lalu harga asli 550378 ditolak sebagai "asing" -> "belum bisa pastikan").
    """
    global _HARGA_CACHE
    key = str(len(konteks)) + ":" + str(hash(konteks) % 10**8)
    if key in _HARGA_CACHE:
        return _HARGA_CACHE[key]
    _bersih = re.sub(r"Rp\s*[\d\.\,]+\s*rb\b", " ", konteks or "", flags=re.I)
    _bersih = re.sub(r"\b\d+\s*rb\b", " ", _bersih, flags=re.I)
    sah: set[int] = set()
    for mm in re.finditer(r"Rp\s*([\d\.\,]+)", _bersih):
        try:
            sah.add(int(re.sub(r"[\.\,]", "", mm.group(1))))
        except Exception:
            pass
    _HARGA_CACHE[key] = sah
    return sah


async def _cari_followup_histori(session: str, t: str, history: list) -> str:
    cands = []
    for h in reversed((history or [])[-6:]):
        try:
            if h.get("role") != "assistant":
                continue
            content = h.get("content", "") or ""
            # skip halu fallback yang generic (bukan listing produk beneran)
            if "yang paling cocok dari koleksi kami" in content:
                continue
            for mm in re.finditer(r"\*{1,2}([^*]{2,60})\*{1,2}", content):
                nm = mm.group(1).strip()
                if "Rp" in nm or re.search(r"\d", nm):
                    continue
                if re.fullmatch(r"(?i)produk\s+[a-d]", nm or ""):
                    continue
                if len(nm) < 3:
                    continue
                if nm not in cands:
                    cands.append(nm)
            for mm in re.finditer(r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,3})\b", content):
                nm = mm.group(1).strip()
                if len(nm) < 5:
                    continue
                if nm.lower() in {"hitam volt", "all black", "untuk kebutuhan kakak", "yang paling cocok"}:
                    continue
                if "Rp" in nm or re.search(r"\d", nm):
                    continue
                if nm not in cands:
                    cands.append(nm)
        except Exception:
            pass
        if len(cands) >= 6:
            break
    if not cands:
        return ""
    validated = []
    for cand in cands[:6]:
        try:
            r = await cari_data_toko(session, cand, detail=False)
            if r and "Tidak ada produk cocok" not in r and "(koneksi katalog gagal" not in r:
                validated.append(cand)
        except Exception:
            pass
        if len(validated) >= 3:
            break
    use = validated if validated else cands[:3]
    ukuran = re.findall(r"\b(3[5-9]|4[0-5]|\d{2,3})\b", t or "")
    _is_qty_only = (t or "").strip().isdigit() and 1 <= int((t or "0").strip()) <= 50
    for c in use[:3]:
        try:
            r = await cari_data_toko(session, c, detail=bool(ukuran))
        except Exception:
            r = ""
        if r and "Tidak ada produk cocok" not in r and "(koneksi katalog gagal" not in r:
            if ukuran and not _is_qty_only:
                keep = []
                for ln in r.splitlines():
                    if not ln.strip().startswith("-"):
                        keep.append(ln)
                        continue
                    if any(re.search(r"(?<![\d.])" + re.escape(u) + r"(?![\d.])", ln) for u in ukuran):
                        keep.append(ln)
                baris = [x for x in keep if x.strip().startswith("-")]
                if baris:
                    return (f"LANJUTAN PEMBAHASAN '{c}' ukuran "
                            f"{'/'.join(ukuran)} (customer bertanya detail produk yang "
                            f"sedang dibahas \u2014 jawab EXACT per warna dari baris ini):\n"
                            + "\n".join(keep))
            return (f"LANJUTAN PEMBAHASAN '{c}' "
                    f"(customer bertanya detail produk yang sedang dibahas):\n" + r)
    return ""


def _validasi_grounding(jawaban: str, konteks: str) -> tuple[bool, str]:
    """True bila jawaban grounded. False + jawaban pengganti aman bila ada harga asing."""
    if not konteks or "(katalog kosong)" in konteks:
        # tanpa data: jawaban TIDAK boleh mengandung harga sama sekali
        if _angka_harga_jawaban(jawaban):
            return False, ("Maaf kak, katalog kami sedang tidak bisa diakses jadi Mina belum bisa "
                           "kasih harga pasti. Boleh tahu kakak cari apa? "
                           "Nanti admin kami bantu cekkan harganya.")
        return True, jawaban
    sah = _angka_harga_konteks(konteks)
    # KATALOG shorthand: jawaban pakai "Rp99rb" itu sah walau sah kosong, izinkan
    _jwb_has_rb = False
    try:
        import re as _re_rb
        _jwb_has_rb = bool(_re_rb.search(r"Rp\s*\d+\s*rb", jawaban or "", _re_rb.I))
    except Exception:
        pass
    if not sah:
        # KATALOG ringkas (RpXXXrb) sengaja di-strip -> sah kosong.
        # Order confirmation (sudah dicatat + harga dari jawaban) -> allow, kasir sudah hitung
        if "Tidak ada produk cocok" in (konteks or ""):
            # order confirmation: jawaban ada "dicatat" atau "Total.*belum termasuk ongkir" -> allow
            _j_low = (jawaban or "").lower()
            if ("dicatat" in _j_low or "pesanan" in _j_low) and _angka_harga_jawaban(jawaban):
                # cek apakah harga di jawaban konsisten dengan total whitelist atau range
                # for order, allow - kasir sudah validasi harga dari tool_context sebelumnya
                return True, jawaban
            if _angka_harga_jawaban(jawaban):
                return False, ("Maaf kak, Mina belum bisa pastikan harga yang tadi. Boleh tahu kakak cari "
                               "produk apa? Nanti Mina cekkan dari katalog kami.")
        if "KATALOG" in (konteks or ""):
            return True, jawaban
        if _jwb_has_rb and "KATALOG" in (konteks or ""):
            return True, jawaban
        return True, jawaban  # konteks kosong/range murni -> tidak bisa validasi angka, lewatkan
    # whitelist Total = unit_price * qty (mis. 147.831 x 5 = 739.155): bila jawaban tulis "147.831 x 5 = 739.155" atau "x 5", total boleh
    # unit_price bisa dari sah atau dari range konteks (agregat)
    try:
        import re as _re4
        _qtys = [int(m.group(1)) for m in re.finditer(r"[x×]\s*(\d+)\b", jawaban or "", re.I)]
        _unit_prices = [int(re.sub(r"[\.\,]", "", m.group(1))) for m in re.finditer(r"Rp\s*([\d\.\,]+)\s*/\s*pcs", jawaban or "", re.I)]
        # juga unit dari konteks range
        _range_mids = []
        try:
            for _mm in re.finditer(r"Rp\s*([\d\.\,]+)\s*[-–]\s*Rp?\s*([\d\.\,]+)", konteks or ""):
                _a = int(re.sub(r"[\.\,]", "", _mm.group(1))); _b = int(re.sub(r"[\.\,]", "", _mm.group(2)))
                _range_mids.append((_a + _b)//2)
        except Exception:
            pass
        _all_units = set(sah) | set(_unit_prices) | set(_range_mids)
        # juga unit exact dari jawaban yg sah (147.831 ada di jawaban tapi tidak di sah range)
        if _unit_prices and _qtys:
            _total_whitelist = set()
            for _u in _all_units:
                for _q in _qtys:
                    _total_whitelist.add(_u * _q)
            asing_tmp = []
            for h in _angka_harga_jawaban(jawaban):
                if h in sah:
                    continue
                if any(abs(h - t) <= max(2000, int(t * 0.01)) for t in _total_whitelist):
                    continue
                # juga bila h ada di range
                if any(lo <= h <= hi for lo, hi in _ranges) or any(abs(h - t) <= max(2000, int(t*0.01)) for t in _total_whitelist):
                    continue
                asing_tmp.append(h)
            asing = asing_tmp
        elif _qtys:
            _total_whitelist = set(u * q for u in _all_units for q in _qtys)
            asing_tmp = []
            for h in _angka_harga_jawaban(jawaban):
                if h in sah:
                    continue
                if any(abs(h - t) <= max(2000, int(t * 0.01)) for t in _total_whitelist):
                    continue
                asing_tmp.append(h)
            asing = asing_tmp
        else:
            asing = [h for h in _angka_harga_jawaban(jawaban) if h not in sah]
    except Exception:
        asing = [h for h in _angka_harga_jawaban(jawaban) if h not in sah]
    # toleransi selisih kecil (pembulatan model, mis. 252950 -> 253000): toleransi 2%
    asing = [h for h in asing if not any(abs(h - s) <= max(2000, int(s * 0.02)) for s in sah)]
    # range-accept (insiden 2026-10-05 18:06: konteks agregat "Rp537.896-Rp561.701"
    # hanya berisi min-max; harga exact valid di antaranya, mis. 550378, DILARANG
    # ditolak. Harga di luar semua range, mis. Produk C 35000, tetap ditolak.)
    _ranges: list[tuple[int, int]] = []
    for _mm in re.finditer(r"Rp\s*([\d\.\,]+)\s*[-–]\s*Rp?\s*([\d\.\,]+)", konteks or ""):
        try:
            _a = int(re.sub(r"[\.\,]", "", _mm.group(1)))
            _b = int(re.sub(r"[\.\,]", "", _mm.group(2)))
            _ranges.append((min(_a, _b), max(_a, _b)))
        except Exception:
            pass
    asing = [h for h in asing if not any(lo <= h <= hi for lo, hi in _ranges)]
    if asing:
        log.warning(f"grounding tolak asing={asing} sah_n={len(sah)} ctx_head={str(konteks)[:300]!r} ans_head={str(jawaban)[:200]!r}")
        # ambil 2-3 contoh produk dari konteks sebagai alternatif (tanpa klaim harga pasti bila ragu)
        _prods: list[str] = []
        try:
            for _ln in str(konteks or "").splitlines():
                _s = _ln.strip()
                if _s.startswith("-") and "|" in _s:
                    _nm = _s[1:].split("|")[0].strip()[:40]
                    if len(_nm) >= 3 and _nm not in _prods:
                        _prods.append(_nm)
                if len(_prods) >= 3:
                    break
        except Exception:
            _prods = []
        # ANTI-HALU: jangan tawarkan produk acak dari konteks yang salah (insiden "pesen all black" -> ditawari Blazer).
        # Kembalikan penolakan jujur agar caller bisa coba fetch ulang atau minta klarifikasi.
        return False, ("Maaf kak, Mina belum bisa pastikan harga yang tadi. Boleh tahu kakak cari "
                       "produk apa? Nanti Mina cekkan dari katalog kami.")
    return True, jawaban


# --- health ---
@app.get("/health")
def health():
    return {"ok": True, "engine": "umkm-engine", "version": "1.0.0"}

@app.get("/")
def root():
    return {"ok": True, "service": "umkm-engine", "webhook": "/webhook/chat-mpwa-umkm"}

# --- main webhook (MPWA Masuk) ---
@app.post("/webhook/chat-mpwa-umkm")
async def webhook_mpwa(request: Request, background_tasks: BackgroundTasks):
    # KRITIS: auth webhook — tolak bila ENGINE_WEBHOOK_SECRET diset tapi kunci tak cocok.
    if ENGINE_WEBHOOK_SECRET:
        import hmac as _hmac
        _got = (request.query_params.get("key") or request.query_params.get("token")
                or request.headers.get("x-engine-key") or request.headers.get("X-Engine-Key") or "")
        if not _got or not _hmac.compare_digest(str(_got), ENGINE_WEBHOOK_SECRET):
            return JSONResponse({"ok": False, "error": "unauthorized"}, 401)
    else:
        global _engine_noauth_warned
        if not _engine_noauth_warned:
            _engine_noauth_warned = True
            log.warning("ENGINE_WEBHOOK_SECRET kosong — webhook tanpa auth. Set ENV untuk mengaktifkan.")
    body = {}
    try:
        body = await request.json()
    except Exception:
        try:
            body = await request.form()
            body = dict(body)
        except Exception:
            pass
    log.info(f"webhook_mpwa hit keys={list(body.keys()) if isinstance(body, dict) else type(body)} body_preview={str(body)[:600]}")
    # MPWA payload varies: {message, from, body, token, ...}
    # Normalize
    raw = body.get("body") if isinstance(body, dict) and isinstance(body.get("body"), dict) else body
    # Extract
    text = ""
    chat_id = ""
    wa_session = ""
    push_name = ""
    # Try MPWA structure — handle BOTH formats:
    # (a) engine test format {token, from, message, pushName}
    # (b) MPWA asli {message, from, name, participant, mpwa_session, bufferImage} (+ query ?mpwa_session)
    if isinstance(raw, dict):
        # deteksi gambar: bufferImage ada -> text minimal "[Gambar]" agar tidak dianggap kosong
        _has_img = bool(raw.get("bufferImage")) or bool((raw.get("body") or {}).get("bufferImage") if isinstance(raw.get("body"), dict) else False) or bool(body.get("bufferImage") if isinstance(body, dict) else False)
        text = raw.get("message") or raw.get("body") or raw.get("text") or ""
        if _has_img and not (text or "").strip():
            text = "[Gambar: bukti transfer]"
        elif _has_img and (text or "").strip().lower() in ("done ya", "done", "sudah transfer", "bukti", "struk"):
            text = f"[Gambar: bukti transfer] {text}"
        chat_id = raw.get("from") or raw.get("chatId") or raw.get("sender") or raw.get("participant") or ""
        wa_session = body.get("token") or body.get("session") or body.get("mpwa_session") or body.get("mpwa_device") or raw.get("session") or raw.get("token") or raw.get("mpwa_session") or raw.get("mpwa_device") or ""
        push_name = raw.get("pushName") or raw.get("name") or ""
        # MPWA may send nested
        if not text and isinstance(body.get("message"), str):
            text = body["message"]
        if not chat_id and body.get("from"):
            chat_id = body["from"]
        if not wa_session and body.get("device"):
            wa_session = body["device"]
        # query param mpwa_session (MPWA asli kirim session via query)
        try:
            _qp = request.query_params
            if not wa_session and _qp.get("mpwa_session"):
                wa_session = _qp.get("mpwa_session")
            if not wa_session and _qp.get("mpwa_device"):
                wa_session = _qp.get("mpwa_device")
        except Exception:
            pass
        # Normalize: from bisa nomor polos / @s.whatsapp.net / @lid -> jadikan @c.us nomor
        try:
            import re as _re
            _num = _re.sub(r"[^0-9]", "", str(chat_id or ""))
            if _num and ("@" not in str(chat_id)):
                chat_id = _num + "@c.us"
            elif "@s.whatsapp.net" in str(chat_id) and _num:
                pass  # biarkan, mpwa_send_text handle keduanya
            # fallback default session bila MPWA tidak kirim (single device)
            if not wa_session:
                log.warning("webhook tanpa session -> ignored")
                return JSONResponse({"ok": True, "ignored": True, "reason": "missing session"})
        except Exception:
            pass
    # Also handle n8n-like wrapped
    if not chat_id and isinstance(body, dict) and body.get("chatId"):
        chat_id = body["chatId"]
    if not text and isinstance(body, dict) and body.get("text"):
        text = body["text"]
    # query param fallback for session
    qp = request.query_params
    if not wa_session and qp.get("token"):
        wa_session = qp["token"]
    if not wa_session and qp.get("session"):
        wa_session = qp["session"]
    # Headers fallback
    if not text:
        text = str(body)[:500] if body else ""
    log.info(f"normalized session={wa_session} chat_id={chat_id} text={text[:120]}")

    if not wa_session or not chat_id:
        # Still ack 200 to avoid MPWA retry storm, but log
        log.warning(f"webhook missing session/chat_id session={wa_session} chat={chat_id}")
        return JSONResponse({"ok": True, "ignored": True, "reason": "missing session/chat_id"})
    # Tolak grup/newsletter/status (hemat kuota, anti balasan nyasar) (2026-10-06)
    _chat_low = str(chat_id).lower()
    if "@g.us" in _chat_low or "newsletter" in _chat_low or _chat_low.startswith("status@"):
        log.info(f"webhook grup/newsletter ignored chat={chat_id}")
        return JSONResponse({"ok": True, "ignored": True, "reason": "group/newsletter"})

    # BRIDGE Handover gate (csku-bridge -> ai_paused) - ponytail: 10 baris, fail-open jika tabel tidak ada
    try:
        import psycopg as _pg
        with _pg.connect(host=PGHOST, user=PGUSER, password=PGPASSWORD, dbname=PGDATABASE, connect_timeout=3) as _bconn:
            _row = _bconn.execute("SELECT ai_paused FROM csku_bridge_state WHERE merchant_session=%s AND customer_chat_id=%s", (wa_session, chat_id)).fetchone()
            if _row and bool(_row[0]):
                log.info(f"bridge paused skip AI session={wa_session} chat={chat_id}")
                return JSONResponse({"ok": True, "paused": True, "reason": "ai_paused via bridge"})
    except Exception as _be:
        log.warning(f"bridge gate fail {_be} (lanjut AI)")

    # Gate-cepat: cek merchant nonaktif sebelum antre+AI. Paket expired ditangani di gate utama
    # sebagai free tier/PAYG, jadi tidak boleh ditolak di sini.
    try:
        _gate_mer = get_merchant(wa_session)
        with pg_conn() as _gconn:
            with _gconn.cursor() as _gcur:
                if _gate_mer is not None and not _gate_mer.get("aktif", True):
                    background_tasks.add_task(_send_text, wa_session, chat_id, "Maaf kak, layanan toko ini sedang nonaktif. Silakan hubungi admin toko ya.")
                    log.info(f"gate-cepat-inactive session={wa_session} chat={chat_id}")
                    return JSONResponse({"ok": True, "rejected": True, "reason": "inactive"})
    except Exception as _ge:
        log.warning(f"gate-cepat fail {_ge} (lanjut background)")

    # Ignore self / system?
    if text.strip().startswith("Mohon menunggu, pesan Anda dialihkan"):
        return JSONResponse({"ok": True, "ignored": True})

    # Background process (burst, antre, AI)
    background_tasks.add_task(_process_guarded, wa_session, chat_id, text, push_name, body)
    return JSONResponse({"ok": True, "queued": True})

async def process_message(session: str, chat_id: str, text: str, push_name: str, raw_body: dict):
    start = time.time()
    msg_id = ""
    try:
        if isinstance(raw_body, dict):
            msg_id = raw_body.get("waMessageId") or raw_body.get("msgId") or raw_body.get("id") or ""
            if not msg_id and isinstance(raw_body.get("data"), dict):
                _d = raw_body["data"]
                _k = _d.get("key") if isinstance(_d.get("key"), dict) else {}
                msg_id = _k.get("id") or _d.get("id") or ""
            if not msg_id and isinstance(raw_body.get("body"), dict):
                msg_id = raw_body["body"].get("waMessageId") or raw_body["body"].get("msgId") or ""
    except Exception:
        pass
    try:
        jam_wib = (datetime.now(timezone.utc).hour + 7) % 24
        merchant_tmp = None
        try:
            merchant_tmp = get_merchant(session)
        except Exception:
            pass
        jam_oper = merchant_tmp.get("jam_operasional") if merchant_tmp else "09.00-21.00"
        jam_mulai, jam_selesai = 9, 21
        try:
            m2 = re.search(r"(\d{1,2})[.:]?\d{0,2}\s*[-–]\s*(\d{1,2})", jam_oper or "")
            if m2:
                jam_mulai, jam_selesai = int(m2.group(1)), int(m2.group(2))
        except Exception:
            pass
        kerja = jam_mulai <= jam_wib < jam_selesai
        seen_detik = random.randint(2, 5)
        ketik_awal_detik = random.randint(1, 2) if kerja else random.randint(2, 3)
        await asyncio.sleep(seen_detik)
        await _presence(session, chat_id, "online")
        await _seen(session, chat_id, msg_id)
        await asyncio.sleep(ketik_awal_detik)
        await _presence(session, chat_id, "composing")
        # Antre + burst concurrent
        async def _antre_wait():
            try:
                with pg_conn() as conn:
                    with conn.cursor() as cur:
                        delay_ms = random.randint(8000, 21000)
                        cur.execute("UPDATE wa_antre_slot SET t_kirim = GREATEST(%s, t_kirim + %s) WHERE id = 1 RETURNING t_kirim", (int(time.time()*1000), delay_ms))
                        row = cur.fetchone()
                        t_kirim = row[0] if row else int(time.time()*1000) + delay_ms
                        conn.commit()
                        wait_ms = max(0, t_kirim - int(time.time()*1000) - delay_ms)
                        wait_ms = min(wait_ms, 25000)
                        if wait_ms > 0:
                            await asyncio.sleep(wait_ms/1000)
            except Exception as e:
                log.warning(f"antre fail {e}")
        async def _keep_composing():
            while True:
                await asyncio.sleep(8)
                try:
                    await _presence(session, chat_id, "composing")
                except Exception:
                    pass
        keep_task = asyncio.create_task(_keep_composing())
        await asyncio.gather(_antre_wait(), asyncio.sleep(0.3))
        keep_task.cancel()
        try:
            await keep_task
        except asyncio.CancelledError:
            pass
        log.info(f"STAGE antre-ok session={session} chat={chat_id}")
        # (slot antre sudah diklaim di atas; blok duplikat dihapus 2026-10-06 — 1 pesan = 1 slot)

        # 2. Burst debounce 1.2s + read wa_burst (optional)
        await asyncio.sleep(1.1)

        # 3. Ambil merchant + cek kuota
        merchant = get_merchant(session)
        nama_toko = merchant["nama_toko"] if merchant else "Toko Kami"
        nama_bot = merchant["nama_bot"] if merchant and merchant.get("nama_bot") else ""
        is_self_admin = False
        try:
            _admin_wa = (merchant.get("admin_wa") or "").strip() if merchant else ""
            _chat_digits = "".join(c for c in chat_id if c.isdigit())
            _admin_digits = "".join(c for c in _admin_wa if c.isdigit())
            if _admin_digits and _chat_digits.endswith(_admin_digits[-8:]) and len(_chat_digits) >= 10:
                is_self_admin = True
        except Exception:
            pass
        # Gate langganan: paket expired langsung menjadi free tier, bukan ditolak.
        # Free tier memakai PAYG @500 setelah kuota free habis.
        try:
            with pg_conn() as conn:
                with conn.cursor() as cur:
                    masa_habis = False
                    try:
                        pk = (merchant.get("paket_kode") or "").strip().lower() if merchant else ""
                        is_free = pk in ("trial", "free") or not pk
                    except Exception:
                        is_free = False
                    if not is_free:
                        cur.execute("SELECT (berlaku_sampai IS NOT NULL AND berlaku_sampai::timestamptz < now()) AS masa_habis FROM wa_merchant WHERE session=%s", (session,))
                        _m = cur.fetchone()
                        masa_habis = bool(_m and _m[0])
                        if masa_habis:
                            log.info(f"STAGE expiry-to-free session={session} chat={chat_id}")
                    if merchant is not None and not merchant.get("aktif", True):
                        await _send_text(session, chat_id, "Maaf kak, layanan toko ini sedang nonaktif. Silakan hubungi admin toko ya.")
                        log.info(f"STAGE gate-inactive session={session} chat={chat_id}")
                        return
        except Exception as e:
            log.warning(f"gate expiry fail {e}")
            await _send_text(session, chat_id, "Mohon menunggu, pesan Anda dialihkan ke CS.")
            return
        # Kuota check: wa_pemakaian_bulanan — jika habis cek & potong PAYG (baru 2026-10-20)
        # free tier limit 0 (habis 3 hari) → setiap balasan wajib PAYG @500
        try:
            with pg_conn() as conn:
                with conn.cursor() as cur:
                    # Free tier hanya 30 balasan sekali pakai selama 3 hari sejak daftar.
                    # Counter PG di-reserve atomik agar paralel chat tidak bisa memakai >30.
                    free_tier = is_free or masa_habis
                    free_dipakai = False
                    if free_tier:
                        # reserve satu free reply atomically pada counter tingkat akun.
                        cur.execute(
                            "UPDATE wa_free_tier_usage SET used = used + 1 "
                            "WHERE user_id=%s AND expires_at > now() AND used < 30 RETURNING used",
                            (merchant.get("user_id"),),
                        )
                        free_dipakai = cur.fetchone() is not None
                        if free_dipakai:
                            conn.commit()
                    cur.execute("SELECT total_pesan, total_tokens FROM wa_pemakaian_bulanan WHERE session=%s AND periode=date_trunc('month', now())::date", (session,))
                    r = cur.fetchone()
                    total_pesan = r[0] if r else 0
                    if free_tier:
                        limit_pesan = 30 if free_dipakai else 0
                    else:
                        limit_pesan = merchant.get("limit_pesan_bulan") or merchant.get("limit_bulan") or 0 if merchant else 0
                    need_payg = not free_dipakai and (not limit_pesan or total_pesan >= limit_pesan)
                    if need_payg:
                        tarif = 500 if free_tier else int(merchant.get("payg_tarif_per_balasan") or 0)
                        if not tarif:
                            pk = (merchant.get("paket_kode") or "").strip().lower()
                            tarif = {"kios": 299, "toko": 166, "gerai": 119}.get(pk, 500)
                        cur2 = conn.cursor()
                        cur2.execute("SELECT COALESCE(payg_saldo_rupiah,0) FROM wa_merchant WHERE session=%s FOR UPDATE", (session,))
                        row_s = cur2.fetchone()
                        saldo = int(row_s[0] if row_s else 0)
                        if saldo < tarif:
                            await _send_text(session, chat_id, f"Maaf kak, kuota habis dan saldo PAYG tidak cukup (saldo Rp{saldo}, tarif Rp{tarif}). Silakan topup saldo dulu ya.")
                            return
                        cur2.execute("UPDATE wa_merchant SET payg_saldo_rupiah = payg_saldo_rupiah - %s WHERE session=%s AND payg_saldo_rupiah >= %s", (tarif, session, tarif))
                        if cur2.rowcount == 0:
                            await _send_text(session, chat_id, f"Maaf kak, saldo PAYG tidak cukup (Rp{saldo}). Silakan topup ya.")
                            conn.rollback()
                            return
                        conn.commit()
                        log.info(f"PAYG kuota-habis-terpakai session={session} tarif={tarif} saldo_sisa={saldo - tarif}")
                    else:
                        conn.rollback() if conn else None
        except Exception as e:
            log.warning(f"gate kuota fail {e}")
            await _send_text(session, chat_id, "Mohon menunggu, pesan Anda dialihkan ke CS.")
            return

        # 4. History (n8n_chat_histories)
        history = []
        try:
            with pg_conn() as conn:
                with conn.cursor() as cur:
                    _hist_key = f"{session}|{chat_id}"
                    _rows = cur.execute("SELECT message FROM n8n_chat_histories WHERE session_id=%s ORDER BY id DESC LIMIT 6", (_hist_key,)).fetchall()
                    if not _rows:
                        # migrasi bertahap: percakapan lama (kunci chat_id saja) tetap terbaca sekali
                        _rows = cur.execute("SELECT message FROM n8n_chat_histories WHERE session_id=%s ORDER BY id DESC LIMIT 6", (chat_id,)).fetchall()
                        if _rows:
                            log.info(f"history-fallback session={session} chat={chat_id} (baris lama)")
                    _rows_hist = _rows
                    for _row in reversed(_rows_hist):
                        (msg,) = _row
                        try:
                            mj = msg if isinstance(msg, dict) else json.loads(msg) if isinstance(msg, str) else {}
                            t = mj.get("type","")
                            c = mj.get("content","") or mj.get("text","") or str(msg)[:500]
                            if t == "human":
                                history.append({"role": "user", "content": c})
                            elif t == "ai":
                                history.append({"role": "assistant", "content": c})
                        except Exception:
                            history.append({"role": "user", "content": str(msg)[:500]})
        except Exception as e:
            log.warning(f"history fail {e}")

        # 5. Build prompt (+ instruksi khusus merchant ini bila ada, kunci per session)
        prompt, _ = build_prompt(nama_toko, nama_bot, (merchant or {}).get("prompt_custom") or "")
        # inject rekening deterministik (sistemik, bukan harap LLM)
        try:
            prompt += _rekening_line(merchant)
        except Exception:
            pass

        # 6. Tool: prefetch sheet — SELALU bawa konteks katalog (anti-halu sistem).
        # Desain lama: prefetch hanya bila ada kata trigger (kondangan/pantai/harga/...).
        # Lubang: "naik gunung" tidak mengandung kata trigger -> konteks katalog KOSONG ->
        # model menjawab tanpa data -> ngarang "Produk C/D". Desain baru: tiap pesan
        # non-sistem SELALU dicover konteks katalog (ringkasan `semua` bila tidak ada
        # kata kunci spesifik). Biaya: 1x fetch sheet per pesan (di-cache per proses).
        _protes = any(k in text.lower() for k in ["segitu", "dikit", "sedikit", "doang", "yakin", "kok gitu", "lah kok", "cuman", "cuma itu", "itu aja", "itu doang", "mana lagi", "kurang", "kecewa"])
        if _protes:
            try:
                _cat = await cari_data_toko(session, "semua")
            except Exception:
                _cat = ""
            tool_context = "\n\nDATA TOKO TERKINI:\n" + (_cat[:3500] if _cat else "(katalog kosong)") + "\n(Customer protes katalog dikit: jawab dengan TOTAL varian + sebut semua kategori di atas, tawarkan bantuan pilih. DILARANG alih, DILARANG tulis tool call.)"
            text_with_ctx = text + tool_context
        # 6b. Tool: prefetch sheet 2 tahap (kata kunci -> fallback semua)
        if _protes:
            pass  # konteks protes sudah disiapkan di atas, jangan timpa
        else:
            tool_context = ""
            _t = text.lower()
            # kata sapaan/komplain/pesanan murni -> bukan pertanyaan katalog, lewati prefetch
            _NONKATALOG = ("terima kasih", "makasih", "oke", "ok ", "siap", "baik kak", "halo", "hai ", "pagi", "siang", "sore", "malam", "assalamualaikum", "permisi", "batal", "ubah pesanan", "ongkir", "resi", "sudah transfer", "bukti", "struk", "komplain", "kecewa", "rusak", "telat", "salah kirim")
            _is_nonkatalog_tmp = any(k in _t for k in _NONKATALOG)
            # history-first juga untuk sapaan (halo/siap) bila ada history produk — biar tidak kehilangan konteks
            _history_ctx = ""
            if history:
                try:
                    _history_ctx = await _cari_followup_histori(session, _t, history)
                except Exception:
                    _history_ctx = ""
            if _is_nonkatalog_tmp:
                # SAPAAN / pesan umum: WAJIB bawa katalog LIVE (bidang apapun) + riwayat bila ada.
                # Akar jawaban kaku ("kosong/tunggu") = konteks kosong saat sapaan. Jangan pernah kosong.
                _live_g = await _katalog_live(session)
                _bagian_g = []
                if _history_ctx:
                    _bagian_g.append("PRODUK YANG SEDANG DIBAHAS (dari riwayat chat):\n" + _history_ctx)
                if _live_g and "Tidak ada produk cocok" not in _live_g and "katalog gagal" not in _live_g.lower():
                    _bagian_g.append("KATALOG TOKO (data live, ini yang dipakai):\n" + _live_g[:2500])
                if _bagian_g:
                    tool_context = "\n\nDATA TOKO TERKINI:\n" + "\n\n".join(_bagian_g) + "\n(Jawab HANYA pakai data di atas. JANGAN menulis 'saya akan mencari/cek stok/tunggu sebentar' - data sudah ada di atas, langsung jawab.)"
                    text_with_ctx = text + tool_context
                else:
                    text_with_ctx = text
            elif not _is_nonkatalog_tmp:
                _stop = {"min","mimin","kak","kakak","mas","mbak","bang","neng","bunda","pak","bu","gan","sis","bro","saya","aku","gue","gw","anda","kamu","kau","dia","mereka","kita","kami","beliau","ini","itu","sini","situ","sana","disini","disitu","disana","kesini","kesana","yang","dan","atau","serta","maupun","tapi","namun","sedangkan","adakah","apakah","ada","adanya","tidak","tak","bukan","belum","sudah","udah","masih","akan","telah","pernah","sempat","ingin","mau","mohon","tolong","minta","coba","liat","lihat","tampilkan","kasih","kasi","dong","deh","sih","ya","kah","kan","lah","pun","kok","nih","apa","apaan","ap","gimana","bagaimana","berapaan","harganya","order","checkout","ambil","carikan","jualan","menjual","toko","halo","hai","pagi","siang","sore","malam","assalamualaikum","permisi","tes","test","cek","admin","cs","katanya","kata","bilang","bilangnya","katnya","aja","saja","doang","enggak","nggak","gak","ngga"}
                _words = [w.strip("?.,! ") for w in __import__("re").split(r"[^a-zA-Z0-9]+", _t) if w]
                _queries = []
                # GENERIK: peta typo hanya dipakai bila kata tujuan BENAR-BENAR ada di katalog merchant ini.
                # Untuk merchant lain (klinik/resto/jasa) peta ini otomatis inert - tidak ada polusi bidang lain.
                _alias_all = {"cino": "chino", "jin": "jeans", "jins": "jeans", "slimtapred": "slim", "tapred": "tapered", "taperd": "tapered", "sandal": "sandal", "sendal": "sandal", "sepatu": "sepatu", "spatu": "sepatu", "kemeja": "kemeja", "kmja": "kemeja", "jilbab": "hijab", "kerudung": "hijab", "tas": "tas", "ransel": "backpack", "rancel": "backpack"}
                _katk2 = set()
                try:
                    _katk2 = await _katalog_kata(session)
                except Exception:
                    _katk2 = set()
                _alias = {k: v for k, v in _alias_all.items() if (v in _katk2)} if _katk2 else {}
                for _w in _words:
                    if len(_w) >= 3 and _w not in _stop and _w not in _queries:
                        _w2 = _alias.get(_w, _w)
                        if _w2 not in _queries:
                            _queries.append(_w2)
                        if _w2 != _w and _w not in _queries:
                            _queries.append(_w)
                _queries = sorted(set(_queries), key=lambda x: (-len(x), x))
                sheet_res = ""
                # PRIORITAS 1: pesanan / lanjutan -> ambil produk dari history dulu (paling akurat, anti salah kategori)
                # history-first: tapi bila _queries ada kata baru yg HIT di sheet, produk baru menang atas history
                # (mengatasi numpang riwayat Boots->sendal)
                _history_res = ""
                if history:
                    try:
                        _history_res = await _cari_followup_histori(session, _t, history)
                    except Exception:
                        _history_res = ""
                # cek apakah ada query baru yg HIT — jika ada, prefer HIT baru
                _new_hit = ""
                _new_hit_q = ""
                if _queries:
                    for _sq in _queries[:4]:
                        try:
                            _tmp = await cari_data_toko(session, _sq)
                        except Exception:
                            _tmp = ""
                        if _tmp and "Tidak ada produk cocok" not in _tmp and "(koneksi katalog gagal" not in _tmp:
                            _new_hit = _tmp
                            _new_hit_q = _sq
                            break
                if _new_hit:
                    _is_product_q = _new_hit_q and len(_new_hit_q) >= 3 and not _new_hit_q.isdigit() and _new_hit_q.lower() not in ("ukuran","size","harga","stok")
                    _hist_has_q = _new_hit_q.lower() in (_history_res or "").lower() if _history_res else False
                    if _is_product_q and (not _history_res or not _hist_has_q):
                        log.info(f"history-skip: query '{_new_hit_q}' HIT, history='{(_history_res or '')[:40]!r}' -> pakai HIT baru")
                        sheet_res = _new_hit
                    elif _history_res:
                        sheet_res = _history_res
                    else:
                        sheet_res = _new_hit
                elif _history_res:
                    sheet_res = _history_res
                    # fallback: bila history berisi miss phrase, coba HIT baru (sandal-gate)
                    try:
                        _sg_miss = any(k in (sheet_res or "").lower() for k in ("tidak ada", "tidak jual", "kosong", "habis"))
                        if _sg_miss and _queries:
                            for _sq in _queries[:3]:
                                try:
                                    _sr = await cari_data_toko(session, _sq)
                                except Exception:
                                    _sr = ""
                                if _sr and "Tidak ada produk cocok" not in _sr and "(koneksi katalog gagal" not in _sr:
                                    log.info("sandal-gate: sheet ADA, pakai sheet ganti history")
                                    sheet_res = _sr
                                    break
                    except Exception:
                        log.warning("sandal-gate fail")
                else:
                    sheet_res = ""
                if not sheet_res and _queries:
                    _best = ""
                    _best_score = -1
                    for _q in _queries[:6]:
                        try:
                            _r = await cari_data_toko(session, _q)
                        except Exception:
                            _r = ""
                        if _r and "Tidak ada produk cocok" not in _r and "(koneksi katalog gagal" not in _r:
                            _score = len(_q) * 10
                            try:
                                _score += _r.count(chr(10) + "-")
                            except Exception:
                                pass
                            if _score > _best_score:
                                _best_score = _score
                                _best = _r
                    if _best:
                        sheet_res = _best
                        log.info(f"retrieval best q score={_best_score} len={len(_best)}")
                if not sheet_res:
                    # tidak ada kata kunci cocok ATAU semua miss -> SELALU fallback ringkasan semua.
                    # Ini yang menutup lubang "naik gunung": model tetap dapat katalog + range harga.
                    # HEADER ADAPTIF (sistemik, semua bidang): bedakan pertanyaan lanjutan vs produk baru.
                    # Frasa "Tidak ada produk cocok" hanya untuk query produk yg benar2 miss;
                    # pertanyaan lanjutan (dapat apa aja / buat apa / yg berbayar / dst) pakai header
                    # netral agar LLM jualan dari katalog, bukan defensif/tunda.
                    try:
                        _all = await cari_data_toko(session, "semua")
                    except Exception:
                        _all = ""
                    _is_lanjutan = (not _queries) or any(
                        k in (text or "").lower() for k in [
                            "dapat apa", "dapat apa aja", "berapa aja", "apa aja",
                            "buat ", "untuk ", "cocok", "bagus", "rekomendasi",
                            "rekomen", "saran", "yang berbayar", "yang gratis",
                            "maksudnya", "gimana", "bagaimana", "kenapa",
                            "bedanya", "perbedaannya", "pilih mana", "mending",
                        ]
                    )
                    if _queries and not _is_lanjutan:
                        sheet_res = "Tidak ada produk cocok untuk pertanyaan ini.\nKATALOG TOKO (untuk tawaran alternatif terdekat):\n" + (_all[:3000] if _all else "(katalog kosong)")
                    else:
                        sheet_res = (
                            "KATALOG TOKO (pertanyaan lanjutan — jawab langsung dari katalog + history chat di atas, "
                            "tawarkan 2-3 item paling dekat + harga EXACT dari data, bersikap seperti konsultan yg jualan; "
                            "DILARANG menunda dengan janji 'cek dulu/sebentar/tunggu' — datanya sudah ada di bawah):\n"
                            + (_all[:3500] if _all else "(katalog kosong)")
                        )
                tool_context = f"\n\nDATA TOKO TERKINI:\n{sheet_res}\n(Jawab HANYA pakai data di atas. Tulis harga EXACT seperti di data (contoh benar: Rp550.378) — DILARANG membulatkan (contoh salah: Rp550.000), DILARANG mengarang. Bila baris banyak, sebut rentang EXACT min-max dari data.)"
                text_with_ctx = text + tool_context
            else:
                # tidak terklasifikasi: tetap bawa katalog live, JANGAN kirim konteks kosong
                _live_e = await _katalog_live(session)
                if _live_e and "Tidak ada produk cocok" not in _live_e and "katalog gagal" not in _live_e.lower():
                    tool_context = "\n\nDATA TOKO TERKINI:\n" + _live_e[:2500] + "\n(Jawab HANYA pakai data di atas. JANGAN menulis 'saya akan mencari/cek' - data sudah ada, langsung jawab.)"
                    text_with_ctx = text + tool_context
                else:
                    text_with_ctx = text
        # JAMINAN DATA (generik, semua bidang): katalog live SELALU disertakan bila konteks toko dipakai.
        # Akar bug: jalur follow-up/riwayat memberi konteks sempit -> LLM & grounding kehilangan harga valid.
        try:
            if "DATA TOKO TERKINI" in (text_with_ctx or ""):
                _live_x = await _katalog_live(session)
                if _live_x and "Tidak ada produk cocok" not in _live_x and "katalog gagal" not in _live_x.lower():
                    _mark = _live_x[:80]
                    if _mark not in (text_with_ctx or ""):
                        _tambahan = "\n\nKATALOG LENGKAP TOKO (data live, sumber resmi harga/stok - JANGAN mengarang di luar ini):\n" + _live_x[:2500]
                        tool_context = (tool_context or "") + _tambahan
                        text_with_ctx = (text_with_ctx or "") + _tambahan
        except Exception as _je:
            log.warning(f"jaminan-data fail {_je}")
        # HYBRID KONSULTAN (domain otomatis tanpa whitelist)
        try:
            _q_web = (text or "").strip()[:120]
            _skip_web = any(k in _q_web.lower() for k in ["jl ","jalan","gang"," rt "," rw ","081","082","083","085","088","089","bukti","transfer","struk","sudah dicatat","bayar","pesanan:"])
            if len(_q_web) >= 4 and not _skip_web and text_with_ctx and "DATA TOKO TERKINI" in text_with_ctx:
                _web_raw = await _cari_web_terbatas(session, _q_web)
                if _web_raw:
                    text_with_ctx = text_with_ctx + "\n\nINFO WEB (pengetahuan umum, ringkas 1-2 kalimat lalu jembatani ke produk/layanan dari DATA TOKO):\n" + _web_raw[:900]
        except Exception:
            pass
        log.info(f"STAGE ctx-ok session={session} chat={chat_id} ctx_len={len(text_with_ctx)}")
        # 7. Call LLM
        answer = await call_llm(prompt, text_with_ctx, history)
        log.info(f"STAGE llm-ok session={session} chat={chat_id} ans_len={len(answer or str())} ans_head={(answer or str())[:80]!r}")
        if not answer or len(answer.strip()) < 2:
            answer = "Mohon menunggu, pesan Anda dialihkan ke CS."
        # 7b. VALIDASI GROUNDING (jaring lapis-2, anti-halu sistem):
        # model kadang tetap ngarang harga walau konteks katalog ada. Periksa setiap
        # "Rp<angka>" di jawaban ada di data sheet; bila ada harga asing -> buang jawaban,
        # ganti penolakan jujur + alternatif dari katalog (tanpa harga karangan).
        try:
            _ground_ok, _ground_fix = _validasi_grounding(answer, tool_context or "")
            if not _ground_ok:
                log.warning("grounding check gagal, jawaban dibuang + diganti aman")
                answer = _ground_fix
        except Exception as _e:
            log.warning(f"grounding check fail {_e}")
        # ANTI-BOCOR: jangan pernah kirim tool-call / JSON mentah ke customer
        try:
            import re as _re2
            _a = answer.strip()
            # pola bocor: [Tool Call: ...], *Cari_Data_Toko(...)*, {"tool":...}, <invoke>, <||DSML||>
            _bocor = bool(_re2.search(r"\[Tool Call:|Cari_Data_Toko\s*\(|\{\s*\"tool\"|\{\s*\"name\"\s*:\s*\"Cari_Data_Toko\"|<invoke|<\|\|DSML|Tool call:|Tool result:|```json|<tool_call|</tool>|<\\n.*Cari_Data_Toko", _a, _re2.I))
            # hanya berisi tool call tanpa teks manusia
            _tanpa_teks = len(_re2.sub(r"\*|_|\[|\]|\(|\)|\"|'|\{|\}|:|,|<|>|/|\\n|\n| ", "", _a).strip()) < 30 or _re2.fullmatch(r"\s*\*?Cari_Data_Toko.*\*?\s*", _a, _re2.I | _re2.S) or _re2.search(r"<tool_call|</tool>|\{\"name\".*Cari_Data_Toko", _a, _re2.I) is not None
            if _bocor or _tanpa_teks:
                log.warning(f"tool-call leak blocked, answer was: {_a[:200]}")
                # fallback ramah sesuai konteks: JANGAN generik.
                # 1) saran/rekomendasi (kata niat umum dari _ACARA + kata katalog merchant)
                #    -> rekomendasi dari tool_context pakai aturan 2.
                # 2) produk/katalog -> sebut 2-3 nama dari tool_context.
                # GENERIK: hanya kata NIAT/Rekomendasi (bahasa umum). Daftar acara khas satu bidang dibuang.
                _ACARA = ["rekomendasi","rekomen","sarankan","saran","cocok","bagus","terbaik","pilihan","buat","untuk","hadiah","kado","acara","formal","santai","kasual","rapi","elegan","keren","murah","premium","hemat"]
                _saran = any(k in text.lower() for k in _ACARA)
                if _saran and tool_context and "Tidak ada produk cocok" not in str(tool_context):
                    _prods = []
                    try:
                        for _ln in str(tool_context or "").splitlines():
                            _s = _ln.strip()
                            if _s.startswith("-") and "|" in _s:
                                _nm = _s[1:].split("|")[0].strip()[:40]
                                if len(_nm) >= 3 and _nm not in _prods:
                                    _prods.append(_nm)
                            if len(_prods) >= 3:
                                break
                    except Exception:
                        _prods = []
                    if _prods:
                        _nbx = (nama_bot or "").strip() or (nama_toko or "").strip() or "kami"
                        answer = f"Rekomendasi {_nbx}: " + ", ".join(_prods) + ". Mau saya cek varian + harganya yang mana kak?"
                    else:
                        answer = "Siap kak, mau saya bantu carikan dari katalog kami? Kira-kira cari apa kak?"
                elif any(k in text.lower() for k in ["produk","katalog","jual","ready","stok","barang","layanan","jasa","menu","daftar","harga"]) \
                        or any(w in (await _katalog_kata(session)) for w in re.split(r"[^a-zA-Z0-9]+", text.lower()) if len(w) >= 4):
                    # ambil 2-3 nama produk dari tool_context bila ada (split aman tanpa regex newline)
                    _prods = []
                    try:
                        for _ln in str(tool_context or "").splitlines():
                            _ln = _ln.strip()
                            if _ln.startswith("-") and "|" in _ln:
                                _nm = _ln[1:].split("|")[0].strip()[:40]
                                if len(_nm) >= 3:
                                    _prods.append(_nm)
                    except Exception:
                        _prods = []
                    if _prods:
                        _daftar = ", ".join(p.strip()[:40] for p in _prods[:3])
                        answer = f"Maaf kak, yang itu lagi kosong. Tapi kami punya {_daftar}. Mau yang mana kak?"
                    else:
                        answer = "Maaf kak, yang itu lagi kosong. Mau saya tampilkan katalog kami kak?"
                else:
                    answer = "Siap kak, biar saya bantu lebih pas - kakak lagi cari apa?"
        except Exception as _e:
            log.warning(f"anti-bocor filter fail {_e}")

        # 7c. ORDER POST-PROCESS (sistemik): bila LLM salah parsing Nama/Alamat/HP atau tidak hitung total/rekening,
        # override deterministik dari text user + sheet + merchant DB. Tahan format apapun.
        try:
            _is_order = any(kw in (text or "").lower() for kw in ["jl ", "jl.", "jalan", "gang", " gg ", " rt ", " rw ", " no ", "blok", "perum", "alamat", "081", "082", "083", "085", "087", "088", "089"]) or ("sudah dicatat" in (answer or "").lower() and any(kw in (answer or "").lower() for kw in ["nama:", "alamat:", "hp:"]))
            _first_word = (text or "").strip().split()[0].lower() if (text or "").strip().split() else ""
            # GENERIK: kata pertama = produk bila ADA DI KATALOG merchant (bidang apa pun), tanpa whitelist produk.
            _is_product_lead = False
            try:
                _katk = await _katalog_kata(session)
                if _katk:
                    _tw = [w for w in (text or "").lower().split() if w]
                    _is_product_lead = bool(_first_word) and (_first_word in _katk or any(w in _katk for w in _tw[:2]))
            except Exception:
                _is_product_lead = False
            # juga bila answer mengandung - Nama: - Alamat: pattern
            if not _is_order and "nama:" in (answer or "").lower() and "alamat:" in (answer or "").lower():
                _is_order = True
            if _is_order:
                _parsed = _parse_pengiriman(text or "")
                _has_nama_hp = _parsed.get("nama") and _parsed.get("hp")
                # bila parsed punya nama+hp, dan answer salah (Ginjl, Merdeka tanpa Jl, atau tanpa total/rekening), patch
                _ans_low = (answer or "").lower()
                _needs_patch = False
                # GENERIK: jawaban dianggap salah bila (a) memuat token nama mentah yg belum dipisah,
                # atau (b) alamat hasil parse tidak ada di jawaban. Tidak ada nama orang / nama jalan hardcoded.
                _raw_tok0 = (text or "").strip().split()[0] if (text or "").strip().split() else ""
                _nama_p0 = (_parsed.get("nama") or "").strip()
                if _nama_p0 and _raw_tok0 and _raw_tok0.lower() != _nama_p0.lower() \
                        and _raw_tok0.lower() in _ans_low and _nama_p0.lower() not in _ans_low:
                    _needs_patch = True
                elif _parsed.get("alamat") and _parsed["alamat"].lower() not in _ans_low:
                    _needs_patch = True
                elif "total" not in _ans_low and "x" in (answer or "").lower() and "rp" in _ans_low:
                    _needs_patch = True  # punya pesanan tapi tidak hitung total
                # rekening belum ada padahal merchant punya
                _has_rek = bool((merchant or {}).get("rekening_bank") and (merchant or {}).get("rekening_norek"))
                _is_order_confirmed = "sudah dicatat" in _ans_low or "dicatat" in _ans_low
                if _has_rek and _is_order_confirmed and "transfer ke" not in _ans_low and "rekening" not in _ans_low and "a.n" not in _ans_low:
                    _needs_patch = True
                if _is_product_lead:
                    _needs_patch = False
                if _needs_patch and (_parsed.get("nama") or _parsed.get("alamat") or _parsed.get("hp")):
                    # hitung total dari history: cari harga satuan terakhir
                    _total_line = ""
                    try:
                        import re as _re3
                        # cari harga dari tool_context atau history (Rp147.831)
                        _price = 0
                        _qty = 0
                        for src in [tool_context or "", str(history or "")]:
                            m = _re3.search(r"Rp\s*([\d\.\,]+)\s*/\s*pcs", src)
                            if m:
                                _price = int(re.sub(r"[\.\,]", "", m.group(1)))
                                break
                        if not _price:
                            for src in [answer or "", tool_context or ""]:
                                m = _re3.search(r"Rp\s*([\d\.\,]+)", src)
                                if m:
                                    _price = int(re.sub(r"[\.\,]", "", m.group(1)))
                                    break
                        # qty dari text/history/answer: "x 4" atau "4 ya" atau "32 olive 4"
                        for src in [text or "", answer or ""]:
                            m = _re3.search(r"[x×]\s*(\d+)\s*(?:pcs|buah|ya|\b)", src, re.I)
                            if m:
                                _qty = int(m.group(1))
                                break
                        if not _qty:
                            m = _re3.search(r"(\d+)\s*ya\b", text or "", re.I)
                            if m:
                                _qty = int(m.group(1))
                        if _price and _qty:
                            _total = _price * _qty
                            _total_line = f"\n  Total {_qty} pcs = Rp{_total:,}".replace(",", ".") + " (belum termasuk ongkir)"
                    except Exception:
                        pass
                    _nama_fix = _parsed.get("nama") or ""
                    _alamat_fix = _parsed.get("alamat") or ""
                    _hp_fix = _parsed.get("hp") or ""
                    # patch answer: ganti baris Nama/Alamat/HP yg salah
                    try:
                        # GENERIK: ganti token nama mentah (menempel penanda alamat) dgn nama hasil parse
                        _raw_tok = (text or "").strip().split()[0] if (text or "").strip().split() else ""
                        if _nama_fix and _raw_tok and _raw_tok.lower() != _nama_fix.lower():
                            answer = re.sub(re.escape(_raw_tok), _nama_fix, answer, flags=re.I)
                        if _nama_fix and f"Nama: {_nama_fix}" not in answer:
                            answer = re.sub(r"-\s*\*\*Nama:\*\*\s*[^\n]+", f"- **Nama:** {_nama_fix}", answer)
                            answer = re.sub(r"-\s*Nama:\s*[^\n]+", f"- Nama: {_nama_fix}", answer)
                        if _alamat_fix:
                            # pastikan Jl ada
                            _alamat_disp = _alamat_fix
                            if "jl" not in _alamat_fix.lower() and "jl" in (text or "").lower():
                                _alamat_disp = "Jl " + _alamat_fix
                            answer = re.sub(r"-\s*\*\*Alamat:\*\*\s*[^\n]+", f"- **Alamat:** {_alamat_disp}", answer)
                            answer = re.sub(r"-\s*Alamat:\s*[^\n]+", f"- Alamat: {_alamat_disp}", answer)
                        if _hp_fix:
                            # only patch HP if answer already has HP line
                            if "HP:" in answer or "hp:" in answer.lower():
                                answer = re.sub(r"-\s*\*\*HP:\*\*\s*[^\n]+", f"- **HP:** {_hp_fix}", answer)
                                answer = re.sub(r"-\s*HP:\s*[^\n]+", f"- HP: {_hp_fix}", answer)
                            answer = re.sub(r"HP-nya saya catat.*", f"HP-nya saya catat {_hp_fix} ya.", answer)
                        if _total_line and "Total" not in answer and "Pesanan:" in answer:
                            answer = re.sub(r"(Pesanan:[^\n]+)", r"\1" + _total_line, answer)
                        # rekening — hanya bila sudah dicatat
                        if _has_rek and _is_order_confirmed and "transfer ke" not in answer.lower():
                            _rek = _rekening_line(merchant)
                            if _rek:
                                _rek_disp = _rek.replace("\nDATA REKENING TOKO (pakai ini bila customer mau bayar, JANGAN karang): ", "").replace("\nDATA REKENING TOKO: ", "")
                                answer = answer.rstrip() + f"\n\nTransfer ke {_rek_disp} — setelah transfer kirim bukti ya kak."
                        log.info(f"order-patch nama={_nama_fix!r} alamat={_alamat_fix!r} hp={_hp_fix!r} total_line={_total_line!r}")
                    except Exception as _pe:
                        log.warning(f"order-patch fail {_pe}")
        except Exception as _oe:
            log.warning(f"order post-process fail {_oe}")

        # 8. Catat history
        try:
            with pg_conn() as conn:
                with conn.cursor() as cur:
                    import json as _js
                    _hist_key_w = f"{session}|{chat_id}"
                    cur.execute("INSERT INTO n8n_chat_histories (session_id, message) VALUES (%s,%s)", (_hist_key_w, _js.dumps({"type":"human","content": text[:2000]})))
                    cur.execute("INSERT INTO n8n_chat_histories (session_id, message) VALUES (%s,%s)", (_hist_key_w, _js.dumps({"type":"ai","content": answer[:2000]})))
                    # catat pemakaian
                    cur.execute("INSERT INTO wa_pemakaian_bulanan (session, periode, total_pesan, total_tokens) VALUES (%s, date_trunc('month', now())::date, 1, %s) ON CONFLICT (session, periode) DO UPDATE SET total_pesan = wa_pemakaian_bulanan.total_pesan + 1, total_tokens = wa_pemakaian_bulanan.total_tokens + EXCLUDED.total_tokens", (session, len(text_with_ctx)//4))
                    conn.commit()
        except Exception as e:
            log.warning(f"save history fail {e}")

        KALIMAT_BANDING = "mohon menunggu, pesan anda dialihkan ke cs"
        norm = answer.lower().replace(".", " ").replace("!", " ").replace("?", " ")
        norm = re.sub(r'\s+', ' ', norm).strip()
        is_alih = "⟦ALIH⟧" in answer or KALIMAT_BANDING in norm
        # bukti transfer: jika sudah lewat kasir, customer dapat "Ok kak tunggu sebentar" bukan alih generic
        _bukti_customer = False
        if is_alih:
            try:
                _bt_low2 = (text or "").lower()
                _bt_has_img2 = bool((raw_body or {}).get("bufferImage")) or bool((raw_body.get("body") or {}).get("bufferImage") if isinstance(raw_body.get("body"), dict) else False)
                _bt_is_gambar2 = _bt_has_img2 or any(kw in _bt_low2 for kw in ["bukti", "transfer", "struk", "receipt", "done ya"])
                if _bt_is_gambar2:
                    _bt_sudah2 = False
                    try:
                        with pg_conn() as _btconn2:
                            with _btconn2.cursor() as _btcur2:
                                _btcur2.execute("SELECT coalesce(max(total),0)>0 FROM wa_order WHERE session=%s AND chat_id=%s AND created_at > now() - interval '24 hours'", (session, chat_id))
                                _bt_sudah2 = bool((_btcur2.fetchone() or [False])[0])
                                if not _bt_sudah2:
                                    _btcur2.execute("SELECT message::text FROM n8n_chat_histories WHERE session_id=%s ORDER BY id DESC LIMIT 8", (chat_id,))
                                    for (_bm2,) in _btcur2.fetchall():
                                        import json as _bjs2
                                        if isinstance(_bm2, str):
                                            try: _bm2 = _bjs2.loads(_bm2)
                                            except: continue
                                        _bc2 = (_bm2.get("content") or "") if isinstance(_bm2, dict) else ""
                                        if "Total" in _bc2 and "belum termasuk ongkir" in _bc2:
                                            _bt_sudah2 = True; break
                    except Exception:
                        _bt_sudah2 = False
                    _bukti_customer = bool(_bt_sudah2 and _bt_is_gambar2)
            except Exception:
                _bukti_customer = False
            if _bukti_customer:
                answer = "Ok kak, tunggu sebentar ya — bukti transfernya kami cek dulu 🙏"
            else:
                answer = varian_alih(kerja)
        # GENERIK: normalisasi nama bot - fallback internal tidak boleh memaksa nama bot satu merchant.
        try:
            _bn = (nama_bot or "").strip() or (nama_toko or "").strip()
            if _bn and _bn != "Mina" and "Mina" in (answer or ""):
                answer = answer.replace("Mina", _bn)
        except Exception:
            pass
        answer = wa_format(answer)
        bubbles = split_bubbles(answer)
        wait_first = durasi_mengetik(bubbles[0]) if bubbles else 2
        await asyncio.sleep(max(1.2, min(6, wait_first * 0.6)))
        for idx, bubble in enumerate(bubbles):
            if idx > 0:
                await _presence(session, chat_id, "paused")
                await asyncio.sleep(random.uniform(0.9, 1.6))
                await _presence(session, chat_id, "composing")
                await asyncio.sleep(max(1.0, min(4, durasi_mengetik(bubble) * 0.5)))
            await _send_text(session, chat_id, bubble)
        await _presence(session, chat_id, "paused")
        log.info(f"done session={session} chat={chat_id} bubbles={len(bubbles)} elapsed={time.time()-start:.1f}s answer_preview={answer[:120]}")
        # Mirror AI answer to Chatwoot via bridge (ponytail: fire-and-forget, non-blocking)
        try:
            import httpx as _hx
            _hx.post("http://csku-bridge:8000/mirror", json={"merchant_session": session, "customer_chat_id": chat_id, "text": answer, "push_name": (nama_bot or nama_toko or "CSku AI"), "is_incoming": False}, timeout=3)
        except Exception as _me:
            log.warning(f"mirror AI to chatwoot fail {_me}")
        # Order-forward: bila jawaban = ringkasan pesanan tercatat, kirim salinan ke admin WA (1x) (2026-10-06)
        # Bukti transfer: HANYA jika sudah lewat kasir (ada wa_order total>0 atau history "Total.*belum termasuk ongkir")
        try:
            _ord_hit = ("sudah dicatat" in answer.lower() and ("total" in answer.lower() or "pesanan" in answer.lower()))
            # bukti: gambar + caption transfer/done, tapi wajib sudah ada pesanan tercatat (kasir)
            _is_bukti = False
            _has_image = False
            try:
                _t_low = (text or "").lower()
                _has_image = bool((raw_body or {}).get("bufferImage")) or bool((raw_body.get("body") or {}).get("bufferImage") if isinstance(raw_body.get("body"), dict) else False)
                _is_gambar_bukti = _has_image or any(kw in _t_low for kw in ["bukti", "transfer", "struk", "receipt", "sea bank", "seaBank", "done ya"])
                if _is_gambar_bukti:
                    # gate: sudah lewat kasir? cek wa_order total>0 dalam 24 jam
                    _sudah_kasir = False
                    try:
                        with pg_conn() as _bconn:
                            with _bconn.cursor() as _bcur:
                                _bcur.execute("SELECT coalesce(max(total),0)>0 FROM wa_order WHERE session=%s AND chat_id=%s AND created_at > now() - interval '24 hours'", (session, chat_id))
                                _sudah_kasir = bool((_bcur.fetchone() or [False])[0])
                                if not _sudah_kasir:
                                    # fallback: history ada Total...belum termasuk ongkir
                                    _bcur.execute("SELECT message::text FROM n8n_chat_histories WHERE session_id=%s ORDER BY id DESC LIMIT 8", (chat_id,))
                                    _rows = _bcur.fetchall()
                                    for (_m,) in _rows:
                                        if isinstance(_m, str):
                                            import json as _js
                                            try: _m = _js.loads(_m)
                                            except: continue
                                        _c = (_m.get("content") or "") if isinstance(_m, dict) else ""
                                        if "Total" in _c and "belum termasuk ongkir" in _c:
                                            _sudah_kasir = True; break
                    except Exception:
                        _sudah_kasir = False
                    _is_bukti = bool(_sudah_kasir and _is_gambar_bukti)
            except Exception:
                _is_bukti = False
            _should_forward = (_ord_hit or _is_bukti)
            # bukti forward meski is_self_admin bila ada gambar (tapi bukti sudah di-gate kasir)
            _allow_self_admin_forward = _is_bukti and _has_image
            if _should_forward and merchant and merchant.get("admin_wa") and (not is_self_admin or _allow_self_admin_forward):
                _adm = "".join(c for c in str(merchant.get("admin_wa")) if c.isdigit())
                if _adm:
                    _adm_jid = _adm + "@c.us" if "@" not in str(merchant.get("admin_wa")) else str(merchant.get("admin_wa"))
                    if _is_bukti:
                        _ringkas = f"[BUKTI TRANSFER MASUK] {nama_toko}\nDari: {push_name or chat_id} ({chat_id})\nBukti: {text[:200] if text else '[Gambar]'}\n— Cek di galeri/kasir, konfirmasi manual ya."
                    else:
                        _ringkas = f"[PESANAN BARU] {nama_toko}\nDari: {push_name or chat_id}\n{answer[:800]}"
                    with pg_conn() as _oconn:
                        with _oconn.cursor() as _ocur:
                            _ocur.execute("SELECT count(*) FROM wa_order WHERE session=%s AND chat_id=%s AND created_at > now() - interval '10 minutes'", (session, chat_id))
                            _oada = (_ocur.fetchone() or [0])[0]
                            if not _oada:
                                _ocur.execute("INSERT INTO wa_order (session, chat_id, customer_name, items, status) VALUES (%s,%s,%s,%s::jsonb,%s)", (session, chat_id, push_name or "", "[]", "menunggu_transfer"))
                                _oconn.commit()
                    await _send_text(session, _adm_jid, _ringkas)
                    log.info(f"order-forward session={session} chat={chat_id} admin={_adm_jid}")
        except Exception as _oe:
            log.warning(f"order-forward fail {_oe}")

    except Exception as e:
        log.error(f"process_message fatal {e}", exc_info=True)
        try:
            await _send_text(session, chat_id, "Mohon menunggu, pesan Anda dialihkan ke CS.")
        except Exception:
            pass

# Also support legacy WAHA webhook path for testing
@app.post("/webhook/chat-umkm-waha")
async def webhook_waha(request: Request, background_tasks: BackgroundTasks):
    return await webhook_mpwa(request, background_tasks)
