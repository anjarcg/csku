"""Hasilkan report.html + summary.json dari results.json.

Laporan swasembada (tanpa dependensi): ringkasan, tabel overflow, tabel kontras,
violation axe, galat konsol/HTTP, dan galeri screenshot (thumbnail merujuk berkas
relatif; gambar bukti overflow di-embed base64 bila ukurannya wajar).
"""
import base64
import html
import json
import os

import settings

OVERFLOW_TOL = 1  # px


def _read_results():
    with open(os.path.join(settings.OUT_DIR, "results.json")) as f:
        return json.load(f)


def _e(s):
    return html.escape(str(s if s is not None else ""))


def derive(results):
    recs = results["records"]
    ov_fail, ct_fail, axe_all, http_bad, js_err = [], [], [], [], []
    for r in recs:
        ov = r.get("overflow") or {}
        sw, cw = ov.get("scrollWidth"), ov.get("clientWidth")
        if sw is not None and cw is not None and sw > cw + OVERFLOW_TOL:
            ov_fail.append(r)
        for pair in (r.get("contrast") or []):
            if pair.get("rasio") is not None and not pair.get("lulus"):
                ct_fail.append((r, pair))
        if r.get("axe") and r["axe"].get("ok"):
            for v in r["axe"].get("violations", []):
                axe_all.append((r, v))
        st = r.get("status")
        if st is None or st >= 400:
            http_bad.append(r)
        if r.get("pageerrors") or any(c.get("type") == "error" for c in (r.get("console") or [])):
            js_err.append(r)
    # agregasi axe per id
    axe_agg = {}
    for r, v in axe_all:
        k = v.get("id")
        a = axe_agg.setdefault(k, {"id": k, "impact": v.get("impact"), "help": v.get("help"),
                                   "description": v.get("description"), "count": 0,
                                   "pages": set(), "example": None})
        a["count"] += v.get("count", 0)
        a["pages"].add("%s/%s" % (r["page"], r["viewport"]))
        if not a["example"] and v.get("examples"):
            a["example"] = v["examples"][0]
    for a in axe_agg.values():
        a["pages"] = sorted(a["pages"])
    return {"recs": recs, "ov_fail": ov_fail, "ct_fail": ct_fail,
            "axe_agg": axe_agg, "http_bad": http_bad, "js_err": js_err}


def _embed_png(rel):
    abspath = os.path.join(settings.OUT_DIR, rel)
    try:
        with open(abspath, "rb") as f:
            return "data:image/png;base64," + base64.b64encode(f.read()).decode()
    except Exception:
        return None


CSS = """
:root{--bg:#0F172A;--card:#1B2336;--card2:#272F42;--fg:#F8FAFC;--muted:#94A3B8;
--border:#475569;--ok:#22C55E;--warn:#F59E0B;--bad:#F87171;--accent:#38BDF8;}
*{margin:0;padding:0;box-sizing:border-box}
body{background:var(--bg);color:var(--fg);font:15px/1.6 system-ui,-apple-system,'Segoe UI',sans-serif}
.wrap{max-width:1180px;margin:0 auto;padding:34px 22px 90px}
h1{font-size:1.7rem;letter-spacing:-.02em}
h2{font-size:1.15rem;margin:34px 0 12px;letter-spacing:-.01em}
h3{font-size:.98rem;margin:20px 0 8px}
a{color:var(--accent)}
.sub{color:var(--muted);margin-top:6px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:14px;margin-top:22px}
.stat{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:16px}
.stat .n{font-size:1.9rem;font-weight:600}
.stat .l{color:var(--muted);font-size:13px}
.stat.bad .n{color:var(--bad)} .stat.ok .n{color:var(--ok)} .stat.warn .n{color:var(--warn)}
.card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:16px;margin:10px 0}
table{width:100%;border-collapse:collapse;font-size:13.5px;margin-top:8px}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--border);vertical-align:top}
th{color:var(--muted);font-weight:500;font-size:12.5px}
code,.mono{font-family:ui-monospace,'JetBrains Mono',monospace;font-size:12.5px}
.pill{display:inline-block;padding:2px 9px;border-radius:999px;font-size:12px;border:1px solid var(--border);color:var(--muted)}
.pill.bad{border-color:var(--bad);color:var(--bad)}
.pill.ok{border-color:var(--ok);color:var(--ok)}
.pill.warn{border-color:var(--warn);color:var(--warn)}
.tbl-wrap{overflow-x:auto;border:1px solid var(--border);border-radius:12px}
.gallery{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:14px;margin-top:10px}
figure{background:var(--card);border:1px solid var(--border);border-radius:12px;overflow:hidden}
figure img{width:100%;display:block;background:#0b1220}
figcaption{padding:8px 10px;font-size:12px;color:var(--muted);border-top:1px solid var(--border)}
figcaption b{color:var(--fg);display:block;font-weight:500}
.empty{color:var(--muted);font-style:italic;padding:10px 0}
details{margin:8px 0}
summary{cursor:pointer;color:var(--muted)}
.hrv{color:var(--bad)}
.foot{margin-top:40px;color:var(--muted);font-size:12.5px;border-top:1px solid var(--border);padding-top:16px}
"""


def build_html(results, d):
    recs = d["recs"]
    n_chk = len(recs)
    # hitung total pasangan kontras
    n_ct = sum(len(r.get("contrast") or []) for r in recs)
    n_axe = sum(a["count"] for a in d["axe_agg"].values())
    ts = results.get("generated_at", "")
    base = results.get("base", "")
    parts = []
    P = parts.append

    P("<!doctype html><html lang='id'><head><meta charset='utf-8'>")
    P("<meta name='viewport' content='width=device-width,initial-scale=1'>")
    P("<title>Laporan Uji Visual — Panel Umkmku</title>")
    P("<style>%s</style></head><body><div class='wrap'>" % CSS)

    P("<h1>Laporan Uji Visual — Panel Umkmku</h1>")
    P("<p class='sub'>Target: <span class='mono'>%s</span> &nbsp;·&nbsp; dibuat: %s UTC &nbsp;·&nbsp; "
      "%d halaman × 3 viewport × 2 skema = <b>%d</b> pemeriksaan</p>" % (_e(base), _e(ts), len(results["pages"]), n_chk))

    # ringkasan
    P("<div class='cards'>")
    P("<div class='stat %s'><div class='n'>%d</div><div class='l'>Overflow horizontal</div></div>"
      % ("bad" if d["ov_fail"] else "ok", len(d["ov_fail"])))
    P("<div class='stat %s'><div class='n'>%d</div><div class='l'>Pasangan kontras gagal</div></div>"
      % ("bad" if d["ct_fail"] else "ok", len(d["ct_fail"])))
    P("<div class='stat %s'><div class='n'>%d</div><div class='l'>Masalah aksesibilitas (axe)</div></div>"
      % ("warn" if n_axe else "ok", n_axe))
    P("<div class='stat %s'><div class='n'>%d</div><div class='l'>HTTP bukan 2xx</div></div>"
      % ("bad" if d["http_bad"] else "ok", len(d["http_bad"])))
    P("<div class='stat %s'><div class='n'>%d</div><div class='l'>Halaman galat JS/konsol</div></div>"
      % ("warn" if d["js_err"] else "ok", len(d["js_err"])))
    P("<div class='stat'><div class='n'>%d</div><div class='l'>Screenshot tersimpan</div></div>"
      % sum(1 for r in recs if r.get("screenshot")))
    P("</div>")

    # 1. overflow
    P("<h2>1. Overflow horizontal</h2>")
    if not d["ov_fail"]:
        P("<p class='ok' style='color:var(--ok)'>Tidak ada halaman yang lebih lebar dari viewport. LULUS.</p>")
    else:
        P("<div class='tbl-wrap'><table><thead><tr><th>Halaman</th><th>Viewport</th><th>Skema</th>"
          "<th>scrollW → clientW</th><th>Lebih (px)</th><th>Elemen penyebab</th></tr></thead><tbody>")
        for r in d["ov_fail"]:
            ov = r["overflow"]
            delta = ov["scrollWidth"] - ov["clientWidth"]
            offs = ov.get("offenders") or []
            ol = "<br>".join(
                "&lt;%s%s&gt; <span class='mono'>%s</span> +%dpx%s" % (
                    _e(o["tag"]),
                    (" id=%s" % _e(o["id"])) if o.get("id") else "",
                    _e(o["cls"][:46]),
                    o["overflow_px"],
                    (" · “%s”" % _e(o["text"][:34])) if o.get("text") else "")
                for o in offs[:5]) or "<span class='empty'>—</span>"
            P("<tr><td>%s</td><td>%s</td><td>%s</td><td class='mono'>%d → %d</td>"
              "<td class='hrv'>+%d</td><td class='mono'>%s</td></tr>" % (
                  _e(r["name"]), _e(r["viewport"]), _e(r["scheme"]),
                  ov["scrollWidth"], ov["clientWidth"], delta, ol))
        P("</tbody></table></div>")

    # 2. kontras
    P("<h2>2. Kontras warna (token tema)</h2>")
    P("<p class='sub'>Token dibaca dari warna terkomputasi <span class='mono'>:root</span> untuk skema "
      "yang sedang aktif (gelap/terang). Ambang WCAG AA: 4,5 teks normal, 3,0 elemen/teks besar.</p>")
    if not d["ct_fail"]:
        P("<p style='color:var(--ok)'>Semua pasangan token lulus ambang. LULUS.</p>")
    else:
        P("<div class='tbl-wrap'><table><thead><tr><th>Halaman</th><th>Viewport</th><th>Skema</th>"
          "<th>Pasangan</th><th>Warna</th><th>Rasio</th><th>Ambang</th></tr></thead><tbody>")
        for r, p in d["ct_fail"]:
            P("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td>"
              "<td class='mono'>%s / %s</td><td class='hrv'>%s</td><td>%s</td></tr>" % (
                  _e(r["name"]), _e(r["viewport"]), _e(r["scheme"]), _e(p["label"]),
                  _e(p["fg"]), _e(p["bg"]), _e(p["rasio"]), _e(p["ambang"])))
        P("</tbody></table></div>")

    # 3. axe
    P("<h2>3. Aksesibilitas (axe-core)</h2>")
    if not d["axe_agg"]:
        P("<p style='color:var(--ok)'>Tidak ada violation. LULUS.</p>")
    else:
        P("<p class='sub'>%d jenis violation, total %d kemunculan (diukur pada skema gelap, tiap viewport).</p>"
          % (len(d["axe_agg"]), n_axe))
        P("<div class='tbl-wrap'><table><thead><tr><th>Aturan</th><th>Dampak</th><th>Jumlah</th>"
          "<th>Keterangan</th><th>Contoh elemen</th></tr></thead><tbody>")
        urut = {"critical": 0, "serious": 1, "moderate": 2, "minor": 3}
        for k in sorted(d["axe_agg"], key=lambda x: urut.get(d["axe_agg"][x]["impact"], 9)):
            a = d["axe_agg"][k]
            cls = "bad" if a["impact"] in ("critical", "serious") else "warn"
            ex = ""
            if a.get("example"):
                ex = "<div class='mono'>%s</div><div class='mono' style='color:var(--muted)'>%s</div>" % (
                    _e((a["example"].get("html") or "")[:120]),
                    _e((a["example"].get("failureSummary") or "")[:180]))
            P("<tr><td class='mono'>%s</td><td><span class='pill %s'>%s</span></td>"
              "<td>%d</td><td>%s</td><td>%s</td></tr>" % (
                  _e(a["id"]), cls, _e(a["impact"] or "-"), a["count"], _e(a["help"]), ex))
        P("</tbody></table></div>")

    # 4. galat
    P("<h2>4. HTTP & konsol</h2>")
    if d["http_bad"]:
        P("<h3>Status bukan 2xx</h3><div class='tbl-wrap'><table><thead><tr>"
          "<th>Halaman</th><th>Viewport</th><th>Skema</th><th>Status</th><th>URL</th></tr></thead><tbody>")
        for r in d["http_bad"]:
            P("<tr><td>%s</td><td>%s</td><td>%s</td><td class='hrv'>%s</td><td class='mono'>%s</td></tr>"
              % (_e(r["name"]), _e(r["viewport"]), _e(r["scheme"]), _e(r.get("status")), _e(r["url"])))
        P("</tbody></table></div>")
    if d["js_err"]:
        P("<h3>Galat JS / konsol</h3>")
        for r in d["js_err"][:40]:
            msgs = [pe for pe in (r.get("pageerrors") or [])]
            msgs += [c["text"] for c in (r.get("console") or []) if c.get("type") == "error"]
            P("<div class='card'><b>%s</b> <span class='pill'>%s/%s</span><div class='mono' style='margin-top:6px'>%s</div></div>"
              % (_e(r["name"]), _e(r["viewport"]), _e(r["scheme"]), "<br>".join(_e(m) for m in msgs[:5])))
    if not d["http_bad"] and not d["js_err"]:
        P("<p style='color:var(--ok)'>Tidak ada galat HTTP maupun konsol. LULUS.</p>")

    # 5. galeri
    P("<h2>5. Galeri screenshot</h2>")
    P("<p class='sub'>Klik judul untuk membuka PNG ukuran penuh. Gambar pada halaman yang gagal overflow "
      "di-embed langsung sebagai bukti.</p>")
    fail_keys = {(r["page"], r["viewport"], r["scheme"]) for r in d["ov_fail"]}
    bypage = {}
    for r in recs:
        bypage.setdefault(r["page"], []).append(r)
    for pid, rows in bypage.items():
        P("<h3>%s</h3><div class='gallery'>" % _e(rows[0]["name"]))
        for r in rows:
            src = r.get("screenshot")
            if not src:
                continue
            key = (r["page"], r["viewport"], r["scheme"])
            use = None
            if key in fail_keys:
                use = _embed_png(src)
            img_src = use or src
            P("<figure><a href='%s'><img loading='lazy' src='%s' alt='%s'></a>"
              "<figcaption><b>%s · %s</b>%s%s</figcaption></figure>" % (
                  _e(src), img_src, _e("%s %s" % (r["name"], r["viewport"])),
                  _e(r["viewport"]), _e(r["scheme"]),
                  (" <span class='pill bad'>overflow</span>" if key in fail_keys else ""),
                  (" <span class='pill'>HTTP %s</span>" % _e(r.get("status"))) if r.get("status") and r.get("status") != 200 else ""))
        P("</div>")

    P("<div class='foot'>Dihasilkan oleh <span class='mono'>tests-visual/report.py</span>. "
      "Jalankan ulang: <span class='mono'>make run</span> (atau <span class='mono'>bash run_visual.sh</span>). "
      "Integrasi regresi: <span class='mono'>make assert</span> / <span class='mono'>pytest tests-visual/test_regress_visual.py</span> "
      "(fail bila ada overflow baru / rasio kontras di bawah ambang).</div>")
    P("</div></body></html>")
    return "\n".join(parts)


def summary_obj(results, d):
    return {
        "base": results.get("base"),
        "generated_at": results.get("generated_at"),
        "checks": len(d["recs"]),
        "pages": len(results["pages"]),
        "overflow_fail": [{"page": r["page"], "viewport": r["viewport"], "scheme": r["scheme"],
                           "delta": r["overflow"]["scrollWidth"] - r["overflow"]["clientWidth"],
                           "offenders": [o["tag"] + ("#" + o["id"] if o["id"] else "") + (("." + o["cls"].split()[0]) if o["cls"] else "")
                                         for o in (r["overflow"].get("offenders") or [])[:3]]}
                          for r in d["ov_fail"]],
        "contrast_fail": [{"page": r["page"], "viewport": r["viewport"], "scheme": r["scheme"],
                           "label": p["label"], "rasio": p["rasio"], "ambang": p["ambang"],
                           "fg": p["fg"], "bg": p["bg"]} for r, p in d["ct_fail"]],
        "axe": {k: {"impact": v["impact"], "count": v["count"], "help": v["help"]}
                for k, v in d["axe_agg"].items()},
        "axe_total": sum(a["count"] for a in d["axe_agg"].values()),
        "http_bad": [{"page": r["page"], "viewport": r["viewport"], "status": r.get("status")} for r in d["http_bad"]],
        "js_error_pages": [{"page": r["page"], "viewport": r["viewport"]} for r in d["js_err"]],
        "screenshots": sum(1 for r in recs if r.get("screenshot")),
    }


def main():
    results = _read_results()
    d = derive(results)
    with open(os.path.join(settings.OUT_DIR, "report.html"), "w") as f:
        f.write(build_html(results, d))
    s = summary_obj(results, d)
    with open(os.path.join(settings.OUT_DIR, "summary.json"), "w") as f:
        json.dump(s, f, indent=2, ensure_ascii=False)
    print("[report] rows=%d overflow=%d contrast=%d axe=%d" % (
        len(d["recs"]), len(d["ov_fail"]), len(d["ct_fail"]), s["axe_total"]))
    print("[report] -> report.html + summary.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())