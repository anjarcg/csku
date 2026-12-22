import urllib.parse, urllib.request, urllib.error, re, http.client, json

lines = open("/data/.admin-credentials", encoding="utf-8").read().splitlines()
vals = [l.strip() for l in lines if l[:1] in (" ", "\t") and l.strip()]
u, p = vals[0], vals[1]
body = urllib.parse.urlencode({"username": u, "password": p})

conn = http.client.HTTPConnection("127.0.0.1", 8000, timeout=15)
conn.request("POST", "/login", body=body,
             headers={"Content-Type": "application/x-www-form-urlencoded"})
r = conn.getresponse()
print("STATUS", r.status)
hdrs = r.getheaders()
print("HEADER_NAMES", [h[0] for h in hdrs])
for k, v in hdrs:
    if k.lower() == "set-cookie":
        print("SETCOOKIE_LEN", len(v), "HAS_TOKEN", "panel_token" in v)
r.read()
conn.close()