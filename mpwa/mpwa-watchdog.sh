#!/bin/sh
# MPWA+UMKM watchdog v3: respect engine_active (fastapi -> engine, else n8n)
set -u
LOG="/var/log/mpwa-watchdog.log"
WA_BODY="${WA_BODY:-}"
DB_PASS=$(grep -oP '^MPWA_DB_PASS=\K.*' /opt/mpwa-uji/.env | tr -d '"' | tr -d '\r')
ENGINE_ACTIVE=$(docker exec umkm-panel python3 -c "import sqlite3; c=sqlite3.connect('/data/panel.db'); print(list(c.execute(\"SELECT value FROM settings WHERE key='engine_active'\"))[0][0])" 2>/dev/null | tr -d "\r\n " 2>/dev/null)
if docker ps --format "{{.Names}}" 2>/dev/null | grep -q "^csku-bridge$"; then
  EXPECTED="http://csku-bridge:8000/webhook/mpwa"
elif [ "$ENGINE_ACTIVE" = "fastapi" ]; then
  EXPECTED="http://umkm-engine:8000/webhook/chat-mpwa-umkm"
else
  EXPECTED="http://n8n-server-n8n-1:5678/webhook/chat-mpwa-umkm"
fi
# 1. devices webhook internal
RAW=$(docker exec mpwa-db mysql -umpwa -p"$DB_PASS" mpwa -N -e "SELECT webhook FROM devices WHERE body='${WA_BODY:?set WA_BODY}' LIMIT 1;" 2>&1 | grep http | tr -d "\r\n ")
if echo "$RAW" | grep -q "Access denied"; then
  echo "$(date -u +'%F %T') watchdog v3: AUTH-DB-GAGAL — password DB salah, semua cek DB nonaktif!" >> "$LOG" 2>&1
fi
if [ "$RAW" != "$EXPECTED" ] && [ "$RAW" != "" ]; then
  echo "$(date -u +'%F %T') watchdog v2: webhook mismatch ($RAW) -> fix" >> "$LOG" 2>&1
  docker exec mpwa-db mysql -umpwa -p"$DB_PASS" mpwa -e "UPDATE devices SET webhook='$EXPECTED' WHERE body='${WA_BODY:?set WA_BODY}';" >/dev/null 2>&1
  docker restart mpwa-node >/dev/null 2>&1
fi
# 2. duplicate devices
CNT=$(docker exec mpwa-db mysql -umpwa -p"$DB_PASS" mpwa -N -e "SELECT COUNT(*) FROM devices WHERE body='${WA_BODY:?set WA_BODY}';" 2>&1 | grep -oE "[0-9]+" | tail -n 1)
if [ "$CNT" != "1" ] && [ "$CNT" != "" ]; then
  echo "$(date -u +'%F %T') watchdog v2: duplicate $CNT -> clean" >> "$LOG" 2>&1
  docker exec mpwa-db mysql -umpwa -p"$DB_PASS" mpwa -e "DELETE FROM devices WHERE id != (SELECT id FROM (SELECT id FROM devices WHERE body='${WA_BODY:?set WA_BODY}' LIMIT 1) t) AND body='${WA_BODY:?set WA_BODY}';" >/dev/null 2>&1
fi
# 3. n8n -> litellm internal reachable?
if ! docker exec n8n-server-n8n-1 timeout 5 getent hosts litellm >/dev/null 2>&1; then
  echo "$(date -u +'%F %T') watchdog v2: n8n cannot resolve litellm (ai-net missing)!" >> "$LOG" 2>&1
fi
if ! docker exec n8n-server-n8n-1 timeout 5 wget -qO- http://litellm:4000/health/liveliness >/dev/null 2>&1; then
  echo "$(date -u +'%F %T') watchdog v2: n8n->litellm http fail" >> "$LOG" 2>&1
fi
# 4. EAI_AGAIN last 5m
if docker logs --since 5m mpwa-node 2>&1 | grep -q "EAI_AGAIN"; then
  echo "$(date -u +'%F %T') watchdog v2: EAI_AGAIN mpwa-node" >> "$LOG" 2>&1
fi
if docker logs --since 15m n8n-server-n8n-1 2>&1 | grep -q "EAI_AGAIN"; then
  echo "$(date -u +'%F %T') watchdog v2: EAI_AGAIN n8n (litellm/callback)" >> "$LOG" 2>&1
fi
# 5. seed-frontend -> argus (chat MCP)
if ! docker exec seed-frontend timeout 5 getent hosts argus >/dev/null 2>&1; then
  echo "$(date -u +'%F %T') watchdog v2: seed-frontend cannot resolve argus (ai-net missing)!" >> "$LOG" 2>&1
  docker network connect ai-net argus >/dev/null 2>&1 || true
fi

# 6. DNS publik + reachability internal mpwa-node -> n8n
if ! getent hosts n8n.sidajaya.shop >/dev/null 2>&1; then
  echo "$(date -u +'%F %T') watchdog v3: DNS publik gagal resolve n8n.sidajaya.shop" >> "$LOG" 2>&1
fi
if ! docker exec mpwa-node timeout 5 getent hosts n8n-server-n8n-1 >/dev/null 2>&1; then
  echo "$(date -u +'%F %T') watchdog v3: mpwa-node tidak bisa resolve n8n-server-n8n-1" >> "$LOG" 2>&1
fi

# rotasi log
tail -n 200 "$LOG" > "$LOG.tmp" 2>/dev/null && mv "$LOG.tmp" "$LOG" 2>/dev/null
exit 0
