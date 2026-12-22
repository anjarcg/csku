# Harness uji visual panel umkmku — pintasan.
.PHONY: run run-isolated run-public run-axe assert report pytest creds clean

# Uji container produksi (mode LIVE, jaringan umkm-panel_default) + gerbang regresi
run:
	bash run_visual.sh

# Uji penuh terisolasi (server salinan + DB seed) -> termasuk halaman admin
run-isolated:
	MODE=isolated bash run_visual.sh

# Uji permukaan publik https://umkmku.sidajaya.shop
run-public:
	MODE=public bash run_visual.sh

# Gerbang ketat (violation axe serious/critical ikut menggagalkan)
run-axe:
	STRICT_AXE=1 bash run_visual.sh

# Buat token uji LIVE di VPS (ditulis ke _creds.env, tak dicetak ke layar)
creds:
	bash make_live_creds.sh

# Gerbang regresi dari out/results.json terakhir (tanpa Docker)
assert:
	python3 assert_regress.py

# Bangun ulang laporan dari results.json terakhir
report:
	python3 report.py

# Regresi via pytest (di dalam image harness)
pytest:
	IMAGE=umkm-visual-harness:latest bash -c 'docker run --rm --network umkm-panel_default \
	  -e BASE_URL=http://127.0.0.1:8099 -v "$$(pwd)":/opt/harness -w /opt/harness \
	  "$$IMAGE" bash -lc "python3 run_visual.py >/dev/null && pytest -q test_regress_visual.py"'

# Bersihkan hasil (tidak menyentuh produksi)
clean:
	rm -rf app out _creds.env requirements-panel.txt results.json report.html summary.json screenshots .data
