
#!/usr/bin/env python3
import sqlite3, os
import psycopg

# Reconcile PAYG: ensure wa_merchant.payg_saldo == users.payg_saldo for linked sessions
panel_db="/data/panel.db"
for p in [panel_db, "/opt/umkm-panel/data/panel.db"]:
    if os.path.exists(p):
        panel_db=p
        break

con=sqlite3.connect(panel_db)
con.row_factory=sqlite3.Row
users=list(con.execute("SELECT id, username, merchant_session, nomor_bot, COALESCE(payg_saldo_rupiah,0) as saldo FROM users WHERE COALESCE(payg_saldo_rupiah,0) > 0 OR merchant_session IS NOT NULL")) 

# PG
pgpass=os.environ.get("PGPASSWORD","")
pghost=os.environ.get("PGHOST","n8n-pgvector")
dsn=f"host={pghost} dbname=chatdb user=n8nuser password={pgpass} port=5432"
pg=psycopg.connect(dsn)
cur=pg.cursor()
drift=0
for u in users:
    sess=(u["merchant_session"] or u["nomor_bot"] or "").strip()
    if not sess: continue
    cur.execute("SELECT COALESCE(payg_saldo_rupiah,0) FROM wa_merchant WHERE session=%s", (sess,))
    row=cur.fetchone()
    if row is None: continue
    pg_saldo=row[0]
    if int(pg_saldo)!=int(u["saldo"]):
        print(f"DRIFT {u['username']} session {sess} panel {u['saldo']} pg {pg_saldo} -> sync PG to panel")
        cur.execute("UPDATE wa_merchant SET payg_saldo_rupiah=%s WHERE session=%s", (int(u["saldo"]), sess))
        drift+=1
pg.commit()
# Also sync back if PG had value but panel 0? Panel is source of truth after PAYG topup
cur2=pg.cursor()
cur2.execute("SELECT session, COALESCE(payg_saldo_rupiah,0) FROM wa_merchant WHERE COALESCE(payg_saldo_rupiah,0) > 0")
for sess, saldo in cur2.fetchall():
    # if no user has this session but PG has saldo, leave (orphan)
    pass
print(f"reconcile done drift={drift}")
