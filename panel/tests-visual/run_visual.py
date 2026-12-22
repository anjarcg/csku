"""Runner uji visual panel umkmku.

Menjalankan server panel ISOLASI (bundel snapshot /app + DB seed di /out/.data),
lalu Chrome headless mengambil screenshot + mengukur overflow + kontras + axe
pada viewport 390 / 768 / 1280 (dua skema warna), dan menulis results.json.

Tidak menyentuh container produksi `umkm-panel` maupun DB-nya.
"""
import json
import os
import subprocess
import sys
import time
import urllib.request

from playwright.sync_api import sync_playwright

import checks
import seed
import settings

PORT = int(os.environ.get("PORT", "8099"))
BASE = os.environ.get("BASE_URL", "").rstrip("/") or ("http://127.0.0.1:%d" % PORT)
ONLY = [x for x in os.environ.get("ONLY", "").split(",") if x]  # smoke: batasi halaman


def log(*a):
    print("[run]", *a, flush=True)


def start_server():
    env = dict(os.environ)
    env["DATA_DIR"] = settings.DATA_DIR
    # netralkan Postgres produksi (halaman info-kuota akan pakai fallback)
    env["PGHOST"] = "127.0.0.1-pg-neutralized"
    env["PGPORT"] = "1"
    env["PG_DSN"] = ""
    for k in ("PGDATABASE", "PGUSER", "PGPASSWORD"):
        env.pop(k, None)
    return subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
         "--port", str(PORT), "--log-level", "warning"],
        cwd=settings.APP_DIR, env=env,
        stdout=open(os.path.join(settings.OUT_DIR, "server.log"), "wb"),
        stderr=subprocess.STDOUT)


def wait_health(url, timeout=90):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with urllib.request.urlopen(url + "/login", timeout=5) as r:
                if r.status < 500:
                    return True
        except Exception:
            pass
        time.sleep(1.5)
    return False


def _load_live_creds():
    """Kredensial mode LIVE dari env (token + uid yang kamu buat di VPS)."""
    return {
        "merchant": {"token": os.environ.get("PANEL_TOKEN_MERCHANT", ""),
                     "empty_token": os.environ.get("PANEL_TOKEN_EMPTY", ""),
                     "uid": int(os.environ.get("MERCHANT_UID", "0") or 0),
                     "empty_uid": int(os.environ.get("MERCHANT_EMPTY_UID", "0") or 0)},
        "admin": {"token": os.environ.get("PANEL_TOKEN_ADMIN", ""),
                  "uid": int(os.environ.get("ADMIN_UID", "0") or 0)},
    }


def _cookies_for(role, kred, base):
    if not kred:
        return []
    tok = None
    if role == "merchant":
        tok = kred["merchant"]["token"]
    elif role == "merchant_empty":
        tok = kred["merchant"]["empty_token"]
    elif role == "admin":
        tok = kred["admin"]["token"]
    if not tok:
        return []
    return [{"name": "panel_token", "value": tok, "url": base}]


def _resolve_path(path, kred):
    uid = (kred or {}).get("admin", {}).get("uid") or (kred or {}).get("merchant", {}).get("uid") or 0
    return path.replace("{uid}", str(uid))


def capture_page(browser, pagecfg, vp_name, scheme, kred, base, do_axe):
    vp = settings.VIEWPORTS[vp_name]
    ctx = browser.new_context(
        viewport={"width": vp["width"], "height": vp["height"]},
        is_mobile=vp["is_mobile"],
        device_scale_factor=vp["device_scale_factor"],
        color_scheme=scheme,
        locale="id-ID",
    )
    ck = _cookies_for(pagecfg["role"], kred, base)
    if ck:
        ctx.add_cookies(ck)
    page = ctx.new_page()
    console, pageerrors, failed = [], [], []
    page.on("console", lambda m: console.append({"type": m.type, "text": m.text[:200]})
            if m.type in ("error", "warning") else None)
    page.on("pageerror", lambda e: pageerrors.append(str(e)[:200]))
    page.on("requestfailed", lambda r: failed.append({"url": r.url[:160],
                                                     "err": (r.failure or "")}))

    url = base + _resolve_path(pagecfg["path"], kred)
    status = None
    err = None
    try:
        resp = page.goto(url, wait_until="load", timeout=45000)
        status = resp.status if resp else None
        page.wait_for_timeout(500)
    except Exception as e:
        err = str(e)[:200]

    rec = {"page": pagecfg["id"], "name": pagecfg["name"], "role": pagecfg["role"],
           "viewport": vp_name, "scheme": scheme, "url": url, "status": status,
           "error": err, "console": console[:15], "pageerrors": pageerrors[:10],
           "requests_failed": failed[:10]}
    try:
        rec["overflow"] = checks.measure_overflow(page)
        toks = checks.read_tokens(page)
        rec["tokens"] = toks
        rec["contrast"] = checks.evaluate_contrast(toks)
    except Exception as e:
        rec["overflow"] = {"error": str(e)[:200]}
        rec["contrast"] = []
        rec["tokens"] = {}
    if do_axe:
        rec["axe"] = checks.axe_run(page)

    # screenshot (full page)
    os.makedirs(settings.SHOT_DIR, exist_ok=True)
    shot = os.path.join(settings.SHOT_DIR, "%s__%s__%s.png" % (pagecfg["id"], vp_name, scheme))
    try:
        page.screenshot(path=shot, full_page=True)
        rec["screenshot"] = os.path.relpath(shot, settings.OUT_DIR)
    except Exception as e:
        rec["screenshot"] = None
        rec["shot_error"] = str(e)[:200]

    ctx.close()
    return rec


def run():
    os.makedirs(settings.OUT_DIR, exist_ok=True)
    os.makedirs(settings.SHOT_DIR, exist_ok=True)

    base = BASE
    isolated = base.startswith("http://127.0.0.1") or base.startswith("http://localhost")
    kred = None
    server = None
    if isolated:
        log("mode ISOLASI: seed DB di", settings.DATA_DIR)
        kred = seed.seed()
        log("seed OK: merchant uid", kred["merchant"]["uid"], "admin uid", kred["admin"]["uid"])
        log("start server panel salinan di", base)
        server = start_server()
        if not wait_health(base):
            log("SERVER GAGAL START — lihat server.log")
            try:
                server.kill()
            except Exception:
                pass
            raise SystemExit(2)
        log("server siap")
    else:
        log("mode LIVE (target:", base, ") — tanpa server lokal, kredensial dari env")
        kred = _load_live_creds()

    results = {"base": base, "mode": "isolated" if isolated else "live",
               "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "viewports": {k: v for k, v in settings.VIEWPORTS.items()},
               "pages": [], "records": []}
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
            for pagecfg in settings.PAGES:
                if ONLY and pagecfg["id"] not in ONLY:
                    continue
                results["pages"].append({k: pagecfg.get(k) for k in ("id", "name", "role", "path")})
                for vp_name in settings.VIEWPORTS:
                    for scheme in ("dark", "light"):
                        do_axe = (scheme == "dark")
                        rec = capture_page(browser, pagecfg, vp_name, scheme, kred, base, do_axe)
                        results["records"].append(rec)
                        ov = rec.get("overflow", {}) or {}
                        log("%-16s %-7s %-5s status=%s scrollW=%s clientW=%s off=%d" % (
                            pagecfg["id"], vp_name, scheme, rec.get("status"),
                            ov.get("scrollWidth"), ov.get("clientWidth"),
                            len(ov.get("offenders") or [])))
                        # tulis progres agar tak hilang bila timeout
                        with open(os.path.join(settings.OUT_DIR, "results.json"), "w") as f:
                            json.dump(results, f, indent=1, ensure_ascii=False)
            browser.close()
    finally:
        if server:
            server.terminate()
            try:
                server.wait(timeout=10)
            except Exception:
                server.kill()

    with open(os.path.join(settings.OUT_DIR, "results.json"), "w") as f:
        json.dump(results, f, indent=1, ensure_ascii=False)
    log("SELESAI. records=", len(results["records"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(run())