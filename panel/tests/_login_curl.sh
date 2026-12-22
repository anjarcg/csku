#!/bin/sh
# Login pakai kredensial dari /data/.admin-credentials di dalam container TANPA mencetak isinya.
set -e
CRED=/data/.admin-credentials
U=$(sed -n "2p" "$CRED" | tr -d "[:space:]")
P=$(sed -n "4p" "$CRED" | tr -d "[:space:]")
JAR=/tmp/.cjar.$$
curl -s -c "$JAR" -o /dev/null -X POST http://127.0.0.1:8000/login \
  --data-urlencode "username=$U" --data-urlencode "password=$P"
TOKEN=$(awk "/panel_token/ {print \$7}" "$JAR" | tail -1)
rm -f "$JAR"
if [ -z "$TOKEN" ]; then echo "LOGIN_FAILED" >&2; exit 1; fi
echo "TOKEN_LEN=$(printf %s "$TOKEN" | wc -c)"
printf %s "$TOKEN" > /tmp/.ptoken
