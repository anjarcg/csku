"""Gerbang regresi visual — dipakai di pipeline/CI.

Aturan GAGAL (exit 1):
  1. Ada overflow horizontal: scrollWidth > clientWidth pada viewport apa pun.
  2. Ada pasangan kontras di bawah ambang (khususnya teks utama < 4,5).
  3. Ada HTTP >= 500 (halaman rusak).
  4. Ada galat JS (pageerror) di halaman mana pun.

axe-core: default TIDAK menggagalkan pipeline (banyak 'minor' warisan); set
STRICT_AXE=1 untuk menggagalkan pada impact serious/critical.

Pakai sebagai fungsi (dari pytest) maupun sebagai skrip:
  python3 assert_regress.py            # baca /out/results.json
  STRICT_AXE=1 python3 assert_regress.py
"""
import json
import os
import sys

import settings

OVERFLOW_TOL = 1


def _log(*a):
    print("[assert]", *a, flush=True)


def checks_from_results(results, strict_axe=None):
    """Kembalikan daftar (judul, daftar-temuan) sebagai hasil gate."""
    if strict_axe is None:
        strict_axe = os.environ.get("STRICT_AXE", "") == "1"
    recs = results["records"]
    fail = {
        "overflow_horizontal": [],
        "kontras_di_bawah_ambang": [],
        "http_5xx": [],
        "galat_js": [],
        "axe_serius": [],
    }
    for r in recs:
        fid = "%s/%s/%s" % (r["page"], r["viewport"], r["scheme"])
        ov = r.get("overflow") or {}
        if ov.get("scrollWidth") is not None and ov.get("clientWidth") is not None \
                and ov["scrollWidth"] > ov["clientWidth"] + OVERFLOW_TOL:
            fail["overflow_horizontal"].append(
                "%s: scrollW=%d clientW=%d (+%dpx)" % (
                    fid, ov["scrollWidth"], ov["clientWidth"],
                    ov["scrollWidth"] - ov["clientWidth"]))
        for p in (r.get("contrast") or []):
            if p.get("rasio") is not None and not p.get("lulus"):
                fail["kontras_di_bawah_ambang"].append(
                    "%s: %s rasio=%s < %s" % (fid, p["label"], p["rasio"], p["ambang"]))
        st = r.get("status")
        if st is None or st >= 500:
            fail["http_5xx"].append("%s: status=%s" % (fid, st))
        for pe in (r.get("pageerrors") or []):
            fail["galat_js"].append("%s: %s" % (fid, pe))
        if strict_axe and r.get("axe") and r["axe"].get("ok"):
            for v in r["axe"]["violations"]:
                if v.get("impact") in ("critical", "serious"):
                    fail["axe_serius"].append("%s: %s (%s)" % (fid, v["id"], v.get("count")))
    return fail


def summary_lines(fail):
    lines = []
    total = 0
    for k, v in fail.items():
        total += len(v)
        if v:
            lines.append("  ✗ %s: %d" % (k, len(v)))
            for item in v[:8]:
                lines.append("      - %s" % item)
            if len(v) > 8:
                lines.append("      … (+%d lagi)" % (len(v) - 8))
        else:
            lines.append("  ✓ %s: 0" % k)
    return total, lines


def main():
    path = os.path.join(settings.OUT_DIR, "results.json")
    if not os.path.exists(path):
        _log("results.json tidak ada — jalankan run_visual.py dulu")
        return 3
    with open(path) as f:
        results = json.load(f)
    fail = checks_from_results(results)
    total, lines = summary_lines(fail)
    _log("gate regresi visual — total temuan:", total)
    for l in lines:
        print(l, flush=True)
    if total == 0:
        print("[assert] LULUS — tidak ada regresi visual.", flush=True)
        return 0
    print("[assert] GAGAL — %d temuan." % total, flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())