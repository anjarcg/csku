#!/bin/bash
# Nightly heal: selaraskan wa_merchant.berlaku_sampai & limit dengan panel (users + langganan)
# Cegah drift 'web bilang aktif 8 Okt tapi bot bilang lewat 1 Okt'
set -e
echo "$(date '+%F %T') heal start" >> /var/log/umkm-heal.log
docker exec umkm-panel python3 -c "
import sqlite3, os
import psycopg
from datetime import datetime, timezone
con=sqlite3.connect('/data/panel.db')
con.row_factory=sqlite3.Row
rows=list(con.execute('SELECT * FROM users WHERE merchant_session IS NOT NULL AND merchant_session != \'\''))
fixed=0
for u in rows:
    u=dict(u)
    sesi=u.get('merchant_session') or u.get('nomor_bot')
    if not sesi:
        continue
    # import after container ready
    try:
        from app.main import sinkron_limit_merchant
        sinkron_limit_merchant(u)
        fixed+=1
    except Exception as e:
        print('heal fail', u['username'], e)
print(f'healed {fixed} merchants')
" 2>&1 >> /var/log/umkm-heal.log
echo "$(date '+%F %T') heal done" >> /var/log/umkm-heal.log
