# Login panel via urllib memakai /data/.admin-credentials. Hanya mencetak status + panjang token.
# Format file: baris label "Username ...:" lalu baris nilai ber-indentasi; sama untuk Password.
import urllib.parse, urllib.request, urllib.error, re

lines = open("/data/.admin-credentials", encoding="utf-8").read().splitlines()
vals = [l.strip() for l in lines if l[:1] in (" ", "\t") and l.strip()]
u, p = vals[0], vals[1]
data = urllib.parse.urlencode({"username": u, "password": p}).encode()
req = urllib.request.Request("http://127.0.0.1:8000/login", data=data, method="POST")
try:
    r = urllib.request.urlopen(req)
    sc = r.getcode()
except urllib.error.HTTPError as e:
    sc = e.code
    r = e
tok = ""
for c in (r.headers.get_all("Set-Cookie") or []):
    m = re.search(r"panel_token=([^;]+)", c)
    if m:
        tok = m.group(1)
print("HTTP", sc, "TOKEN_LEN", len(tok))
open("/tmp/.ptoken", "w").write(tok)
