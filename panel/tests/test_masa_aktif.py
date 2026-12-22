"""Regression test FIX drift masa aktif panel <-> engine (2026-10-09).

Fokus (task):
(a) POST /admin/users/{uid}/edit dengan field `langganan_expires_at` KOSONG TIDAK boleh
    menulis NULL ke users.langganan_expires_at bila langganan.berakhir_at aktif.
(b) rekonsiliasi_masa_aktif() menutup drift: users NULL + langganan aktif 13 Okt
    -> users.langganan_expires_at jadi 2026-10-13T16:59:59+00:00 (UTC).
(c) GET /admin/api/rekonsiliasi-dryrun mendeteksi drift TANPA mengubah data.

Jalan tanpa pytest:  PANEL_MAIN=/app/app/main.py python3 test_masa_aktif.py
Opsional pytest:     PANEL_MAIN=/app/app/main.py python3 -m pytest test_masa_aktif.py
"""
import importlib.util
import os
import sqlite3
import sys
import tempfile
import unittest

# 13 Okt 2026 23:59:59 WIB == 2026-10-13T16:59:59+00:00  (round-trip form admin)
BERAKHIR_WIB_ISO = "2026-10-13T23:59:59+07:00"
BERAKHIR_UTC_ISO = "2026-10-13T16:59:59+00:00"
TRIAL_LAMA_ISO = "2026-10-08T05:55:37.932801+00:00"
SESI_UJI = "6289999990001"          # sesi fiktif, tidak ada di engine
MAIN_PY = os.environ.get("PANEL_MAIN", "/app/app/main.py")


def _load_mod(data_dir: str):
    """Muat main.py sebagai modul segar yang menunjuk ke data_dir (DB temp)."""
    os.environ["DATA_DIR"] = data_dir
    spec = importlib.util.spec_from_file_location("panel_main_under_test", MAIN_PY)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["panel_main_under_test"] = mod
    spec.loader.exec_module(mod)
    return mod


def _seed(mod, *, username="gin", langganan_expires_at=None,
          lg_status="aktif", lg_berakhir=BERAKHIR_WIB_ISO):
    """Isi DB temp: 1 user + 1 langganan + 1 admin bertoken. Kembalikan (admin_id, uid)."""
    mod.init_db()
    with sqlite3.connect(mod.DB_PATH) as c:
        c.execute("INSERT INTO users (username, password_hash, salt, created_at,"
                  " trial_expires_at, langganan_expires_at, merchant_session, is_admin, aktif)"
                  " VALUES (?, 'x', 'x', ?, ?, ?, ?, 0, 1)",
                  (username, mod.now_iso(), TRIAL_LAMA_ISO, langganan_expires_at, SESI_UJI))
        uid_db = c.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()[0]
        if lg_berakhir is not None:
            c.execute("INSERT INTO langganan (user_id, paket_id, status, sumber, mulai_at,"
                      " berakhir_at, nominal, mata_uang, catatan, dibuat_at, diperbarui_at)"
                      " VALUES (?, NULL, ?, 'manual', ?, ?, 0, 'IDR', 'uji', ?, ?)",
                      (uid_db, lg_status, mod.now_iso(), lg_berakhir, mod.now_iso(), mod.now_iso()))
        c.execute("INSERT INTO users (username, password_hash, salt, created_at,"
                  " trial_expires_at, langganan_expires_at, is_admin, aktif)"
                  " VALUES ('zz_admin_uji', 'x', 'x', ?, ?, ?, 1, 1)",
                  (mod.now_iso(), mod.now_iso(), mod.now_iso()))
        adm = c.execute("SELECT id FROM users WHERE username='zz_admin_uji'").fetchone()[0]
        c.execute("INSERT INTO auth_tokens (token, user_id, created_at) VALUES ('tokadm', ?, ?)",
                  (adm, mod.now_iso()))
    return adm, uid_db


class TestDriftMasaAktif(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="umkmtest_")
        self.mod = _load_mod(self.tmp)
        self.adm, self.uid = _seed(self.mod)

    def _baca(self, sql, args=()):
        with sqlite3.connect(self.mod.DB_PATH) as c:
            return c.execute(sql, args).fetchone()[0]

    # ---------------------------------------------------------------- (a)
    def test_a_edit_kosong_tidak_null(self):
        from fastapi.testclient import TestClient
        with sqlite3.connect(self.mod.DB_PATH) as c:
            c.execute("UPDATE users SET langganan_expires_at=NULL WHERE id=?", (self.uid,))
            c.execute("UPDATE langganan SET berakhir_at=? WHERE user_id=?",
                      (BERAKHIR_WIB_ISO, self.uid))
        # admin buka form edit, biarkan field langganan KOSONG, simpan
        r = TestClient(self.mod.app).post(
            f"/admin/users/{self.uid}/edit",
            data={"username": "gin", "trial_expires_at": "2026-10-08T05:55:37",
                  "langganan_expires_at": "", "aktif": "on"},
            cookies={"panel_token": "tokadm"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json().get("ok"), r.text)
        users_lg = self._baca("SELECT langganan_expires_at FROM users WHERE id=?", (self.uid,))
        lg_berakhir = self._baca(
            "SELECT berakhir_at FROM langganan WHERE user_id=? ORDER BY id DESC LIMIT 1", (self.uid,))
        self.assertIsNotNone(users_lg, "FIX1 gagal: users.langganan_expires_at jadi NULL")
        self.assertEqual(users_lg, BERAKHIR_UTC_ISO)
        self.assertEqual(lg_berakhir, BERAKHIR_UTC_ISO, "panel users != langganan -> masih drift")

    # ---------------------------------------------------------------- (b)
    def test_b_rekonsiliasi_tutup_drift(self):
        with sqlite3.connect(self.mod.DB_PATH) as c:
            c.row_factory = sqlite3.Row
            c.execute("UPDATE users SET langganan_expires_at=NULL WHERE id=?", (self.uid,))
            c.execute("UPDATE langganan SET berakhir_at=? WHERE user_id=?",
                      (BERAKHIR_WIB_ISO, self.uid))
            u = dict(c.execute("SELECT * FROM users WHERE id=?", (self.uid,)).fetchone())
        hasil = self.mod.rekonsiliasi_masa_aktif(u)
        self.assertTrue(hasil.get("diperbarui"), hasil)
        baru = self._baca("SELECT langganan_expires_at FROM users WHERE id=?", (self.uid,))
        self.assertEqual(baru, BERAKHIR_UTC_ISO)

    # ---------------------------------------------------------------- (c)
    def test_c_dryrun_deteksi_drift_readonly(self):
        from fastapi.testclient import TestClient
        with sqlite3.connect(self.mod.DB_PATH) as c:
            c.execute("UPDATE users SET langganan_expires_at=NULL WHERE id=?", (self.uid,))
            c.execute("UPDATE langganan SET berakhir_at=? WHERE user_id=?",
                      (BERAKHIR_WIB_ISO, self.uid))
            sebelum = c.execute("SELECT langganan_expires_at FROM users WHERE id=?",
                                (self.uid,)).fetchone()[0]
        r = TestClient(self.mod.app).get("/admin/api/rekonsiliasi-dryrun",
                                         cookies={"panel_token": "tokadm"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body.get("ok"), body)
        self.assertGreaterEqual(body["jumlah_drift"], 1, body)
        kenai = [d for d in body["drift"] if d["user_id"] == self.uid]
        self.assertEqual(len(kenai), 1, body)
        self.assertEqual(kenai[0]["target_seharusnya"], BERAKHIR_UTC_ISO)
        sesudah = self._baca("SELECT langganan_expires_at FROM users WHERE id=?", (self.uid,))
        self.assertEqual(sebelum, sesudah, "dryrun harus read-only (tidak mengubah data)")


if __name__ == "__main__":
    unittest.main(verbosity=2)
