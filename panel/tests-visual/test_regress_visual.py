"""Uji pytest yang membungkus jalannya harness + gerbang regresi.

Berjalan DI DALAM container playwright (lihat run_visual.sh), jadi bisa dipakai
di pipeline:  pytest -q tests-visual/test_regress_visual.py

  - test_harness_runs    : jalankan run_visual.py, pastikan results.json berisi
                           semua halaman × viewport × skema.
  - test_reports_built   : report.html + summary.json terbentuk.
  - test_no_visual_regress: gerbang assert_regress (overflow/kontras/5xx/JS) lulus.

Env: STRICT_AXE=1 untuk ikut menggagalkan pada violation axe serious/critical.
"""
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import settings            # noqa: E402
import assert_regress      # noqa: E402


def _results():
    with open(os.path.join(settings.OUT_DIR, "results.json")) as f:
        return json.load(f)


def test_harness_runs():
    """Harness menghasilkan satu record untuk setiap halaman × viewport × skema."""
    subprocess.run([sys.executable, os.path.join(HERE, "run_visual.py")], check=True)
    subprocess.run([sys.executable, os.path.join(HERE, "report.py")], check=True)
    res = _results()
    expected = len(settings.PAGES) * len(settings.VIEWPORTS) * 2
    assert len(res["records"]) == expected, (
        "record tidak sesuai: %d vs %d" % (len(res["records"]), expected))
    # setiap record harus punya overflow terukur & screenshot
    for r in res["records"]:
        assert "overflow" in r and "scrollWidth" in r["overflow"], r["page"]
        assert r.get("screenshot"), "screenshot hilang untuk %s/%s" % (r["page"], r["viewport"])


def test_reports_built():
    assert os.path.exists(os.path.join(settings.OUT_DIR, "report.html"))
    assert os.path.exists(os.path.join(settings.OUT_DIR, "summary.json"))


def test_no_visual_regress():
    """Gerbang utama: tidak ada overflow baru, kontras lulus, tanpa 5xx/galat JS."""
    fail = assert_regress.checks_from_results(_results())
    total, lines = assert_regress.summary_lines(fail)
    assert total == 0, "regresi visual terdeteksi:\n" + "\n".join(lines)