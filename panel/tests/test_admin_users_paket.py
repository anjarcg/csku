"""Regression test: pilihan PAKET di Tambah pengguna + dampak ke masa aktif (2026-10-09).

Fokus:
(1) GET /admin/users menyediakan daftar paket (paket_list) + <select name="paket_id"> di form.
(2) POST /admin/users TANPA paket_id tetap jalan (perilaku lama: trial + masa langganan manual).
(3) POST /admin/users DENGAN paket_id -> user dibuat, langganan aktif tercatat dengan paket itu,
    dan users.langganan_expires_at = masa_langganan_hari paket.
(4) paket_id tidak valid -> ditolak (400), tidak ada user setengah jadi.

Jalan tanpa pytest:  PANEL_MAIN=/app/app/main.py python3 test_admin_users_paket.py
Opsional pytest:     PANEL_MAIN=/app/app/main.py python3 -m pytest test_admin_users_paket.py
"""
import importlib.util
import os
import sqlite3
import sys
import tempfile
import unittest

MAIN_PY = os.environ.get("PANEL_MAIN", "/app/app/main.py")


def _load_mod(data_dir: str):
    os.environ["DATA_DIR"] = data_dir
    spec = importlib.util.spec_from_file_location("panel_main_paket", MAIN_PY)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["panel_main_paket"] = mod
    spec.loader.exec_module(mod)
    return mod


def _seed_admin(mod):
    mod.init_db()
    with sqlite3.connect(mod.DB_PATH) as c:
        c.execute("INSERT INTO users (username, password_hash, salt, created_at,"
                  " trial_expires_at, langganan_expires_at, is_admin, aktif)"
                  " VALUES ('zz_admin_uji', 'x', 'x', ?, ?, ?, 1, 1)",
                  (mod.now_iso(), mod.now_iso(), mod.now_iso()))
        adm = c.execute("SELECT id FROM users WHERE username='zz_admin_uji'").fetchone()[0]
        c.execute("INSERT INTO auth_tokens (token, user_id, created_at) VALUES ('tokadm', ?, ?)",
                  (adm, mod.now_iso()))
    return adm


class TestTambahPenggunaPaket(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="umkmtest_paket_")
        self.mod = _load_mod(self.tmp)
        _seed_admin(self.mod)

    def _paket(self, kode="kios"):
        return self.mod.ambil_paket(kode=kode)

    def _baca1(self, sql, args=()):
        with sqlite3.connect(self.mod.DB_PATH) as c:
            return c.execute(sql, args).fetchone()

    # ---------------------------------------------------------------- (1)
    def test_1_halaman_menyediakan_pilihan_paket(self):
        from fastapi.testclient import TestClient
        r = TestClient(self.mod.app).get("/admin/users", cookies={"panel_token": "tokadm"})
        self.assertEqual(r.status_code, 200, r.text)
        html = r.text
        self.assertIn('name="paket_id"', html, "form tidak punya select paket")
        self.assertIn('<option value="">Uji coba saja (default)</option>', html)
        # ketiga paket seed harus muncul sebagai opsi
        for kode in ("kios", "toko", "gerai"):
            p = self._paket(kode)
            self.assertIsNotNone(p, f"paket seed {kode} tidak ada")
            self.assertIn(f'value="{p["id"]}"', html, f"opsi paket {kode} hilang")

    # ---------------------------------------------------------------- (2)
    def test_2_tanpa_paket_perilaku_lama(self):
        from fastapi.testclient import TestClient
        r = TestClient(self.mod.app).post(
            "/admin/users",
            data={"username": "tanpa_paket", "password": "rahasia123", "langganan_hari": "10"},
            cookies={"panel_token": "tokadm"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json().get("ok"), r.text)
        row = self._baca1("SELECT id, langganan_expires_at FROM users WHERE username='tanpa_paket'")
        self.assertIsNotNone(row, "user tanpa paket tidak dibuat")
        self.assertIsNotNone(row[1], "masa langganan 10 hari harus terisi")
        # tanpa paket tidak menulis baris langganan 'aktif'
        lg = self._baca1("SELECT COUNT(*) FROM langganan WHERE user_id=? AND status='aktif'", (row[0],))
        self.assertEqual(lg[0], 0, "tanpa paket seharusnya tidak membuat langganan aktif")

    # ---------------------------------------------------------------- (3)
    def test_3_dengan_paket_catat_langganan_aktif(self):
        from fastapi.testclient import TestClient
        p = self._paket("toko")
        self.assertIsNotNone(p)
        r = TestClient(self.mod.app).post(
            "/admin/users",
            data={"username": "pakai_paket", "password": "rahasia123",
                  "langganan_hari": "1", "paket_id": str(p["id"])},
            cookies={"panel_token": "tokadm"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body.get("ok"), r.text)
        self.assertIn(p["nama"], body.get("message", ""), body)
        row = self._baca1("SELECT id, langganan_expires_at FROM users WHERE username='pakai_paket'")
        self.assertIsNotNone(row, "user berpaket tidak dibuat")
        uid, expires = row
        lg = self._baca1(
            "SELECT paket_id, status, nominal FROM langganan WHERE user_id=? ORDER BY id DESC LIMIT 1",
            (uid,))
        self.assertIsNotNone(lg, "baris langganan tidak tercatat")
        self.assertEqual(lg[0], p["id"], "langganan menunjuk paket yang salah")
        self.assertEqual(lg[1], "aktif", "status langganan harus aktif")
        self.assertEqual(lg[2], int(p["harga_bulan"]), "nominal harus harga paket")
        # masa langganan mengikuti paket (30 hari), bukan isian 1 hari
        tgl = self.mod._dt(expires)
        selisih = (tgl - self.mod.datetime.now(self.mod.timezone.utc)).days
        self.assertGreaterEqual(selisih, int(p["masa_langganan_hari"]) - 2,
                                f"masa langganan {selisih} hari tidak mengikuti paket")
        # paket_nama tampil di daftar
        html = TestClient(self.mod.app).get("/admin/users",
                                            cookies={"panel_token": "tokadm"}).text
        self.assertIn(p["nama"], html)

    # ---------------------------------------------------------------- (4)
    def test_4_paket_tidak_valid_ditolak(self):
        from fastapi.testclient import TestClient
        r = TestClient(self.mod.app).post(
            "/admin/users",
            data={"username": "paket_salah", "password": "rahasia123", "paket_id": "999999"},
            cookies={"panel_token": "tokadm"})
        self.assertEqual(r.status_code, 400, r.text)
        self.assertFalse(r.json().get("ok"), r.text)
        sisa = self._baca1("SELECT COUNT(*) FROM users WHERE username='paket_salah'")
        self.assertEqual(sisa[0], 0, "user tidak boleh dibuat bila paket tidak valid")


if __name__ == "__main__":
    unittest.main(verbosity=2)
