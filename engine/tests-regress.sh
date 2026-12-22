#!/bin/bash
# Regression test umkm-engine (FastAPI :48331). Read-only thd produksi kecuali
# webhook sandbox (session uji-tidak-ada + nomor uji 6281xxx). JANGAN pakai nomor asli.
# Cara pakai: bash /opt/umkm-engine/tests/regress.sh
# Lolos = semua baris PASS.
E=http://127.0.0.1:48331
P=0; F=0
ok()  { P=$((P+1)); echo "PASS $1"; }
bad() { F=$((F+1)); echo "FAIL $1 -- $2"; }
echo "== T1 grup ditolak =="
R=$(curl -s -m 20 -X POST "$E/webhook/chat-mpwa-umkm?mpwa_session=uji-tidak-ada" -H 'Content-Type: application/json' -d '{"from":"6281111111111@g.us","message":"halo"}')
echo "$R" | grep -q 'group/newsletter' && ok T1 || bad T1 "$R"
echo "== T2 tanpa session ditolak =="
R=$(curl -s -m 20 -X POST "$E/webhook/chat-mpwa-umkm" -H 'Content-Type: application/json' -d '{"from":"6281111111111@c.us","message":"halo"}')
echo "$R" | grep -q 'missing session' && ok T2 || bad T2 "$R"
echo "== T3 expired ditolak KILAT (<5s) =="
T0=$(date +%s)
R=$(curl -s -m 30 -X POST "$E/webhook/chat-mpwa-umkm?mpwa_session=6281234560023" -H 'Content-Type: application/json' -d '{"from":"6281111111111@c.us","message":"halo kak"}')
DT=$(($(date +%s) - T0))
echo "$R" | grep -q '"rejected":true' && [ "$DT" -lt 5 ] && ok "T3 (${DT}s)" || bad T3 "$R ${DT}s"
echo "== T4 pesan normal queued =="
R=$(curl -s -m 30 -X POST "$E/webhook/chat-mpwa-umkm?mpwa_session=uji-tidak-ada" -H 'Content-Type: application/json' -d '{"from":"6281999888000@c.us","message":"halo kak"}')
echo "$R" | grep -q '"queued":true' && ok T4 || bad T4 "$R"
echo "== T5 satu pesan satu slot antre =="
C=$(grep -c 'wa_antre_slot' /opt/umkm-engine/app/main.py)
[ "$C" = "1" ] && ok "T5 (1 ref)" || bad T5 "$C refs"
echo "== T6 tanpa secret di source =="
grep -rn 'Kucingilang13\|password.*=.*".\{4,\}"' /opt/umkm-engine/app/main.py | grep -vi 'password=password\|password=PGPASSWORD\|password=MPWA' | grep -q . && bad T6 "secret di source" || ok T6
echo "== T7 pola error-200 lengkap =="
grep -q 'your request was rejected' /opt/umkm-engine/app/main.py && grep -q 'empty reply on' /opt/umkm-engine/app/main.py && ok T7 || bad T7 "pola kurang"
echo "== T8 .env 600 =="
[ "$(stat -c %a /opt/umkm-engine/.env)" = "600" ] && ok T8 || bad T8 "$(stat -c %a /opt/umkm-engine/.env)"
echo "== T9 health =="
curl -s -m 15 $E/health | grep -q '"ok":true' && ok T9 || bad T9 "health"
echo "HASIL: PASS=$P FAIL=$F"
[ "$F" = "0" ]
