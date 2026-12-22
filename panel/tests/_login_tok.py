# Ambil token sesi panel. Token ditulis ke stdout (pengguna skrip yang mengalihkan ke file rahasia).
import urllib.parse, re, http.client

lines = open("/data/.admin-credentials", encoding="utf-8").read().splitlines()
vals = [l.strip() for l in lines if l[:1] in (" ", "\t") and l.strip()]
u, p = vals[0], vals[1]
body = urllib.parse.urlencode({"username": u, "password": p})
conn = http.client.HTTPConnection("127.0.0.1", 8000, timeout=15)
conn.request("POST", "/login", body=body,
             headers={"Content-Type": "application/x-www-form-urlencoded"})
r = conn.getresponse()
tok = ""
for k, v in r.getheaders():
    if k.lower() == "set-cookie":
        m = re.search(r"panel_token=([^;]+)", v)
        if m:
            tok = m.group(1)
r.read()
conn.close()
print(tok, end="")
