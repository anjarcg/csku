import os, urllib.request, urllib.error
b = os.environ.get("WAHA_BASE", "http://waha:3000")
k = os.environ.get("WAHA_API_KEY", "")

print("== status tiap session ==")
for s in ["6289675443679", "6281234560022", "6281234560023", "uji-tidak-ada"]:
    try:
        r = urllib.request.Request(b + "/api/" + s, headers={"X-Api-Key": k})
        d = urllib.request.urlopen(r, timeout=10).read().decode()[:200]
        print(s, "-> ADA:", d)
    except urllib.error.HTTPError as e:
        print(s, "-> HTTP", e.code)
    except Exception as e:
        print(s, "-> ERR", str(e)[:80])

print("== webhooks terdaftar ==")
try:
    r = urllib.request.Request(b + "/api/webhooks", headers={"X-Api-Key": k})
    print(urllib.request.urlopen(r, timeout=10).read().decode()[:600])
except Exception as e:
    print("ERR webhooks:", str(e)[:120])
