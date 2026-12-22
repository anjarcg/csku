#!/usr/bin/env python3
"""Isi nilai default/kosong di .env tiap service supaya nyambung ke stack lokal.

Sumber kebenaran: .env di root repo (PGPASSWORD, MPWA_DB_PASS).
Idempoten: hanya mengubah key yang ada di file .env service.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read_env(path):
    data = {}
    if not os.path.exists(path):
        return data
    for line in open(path, encoding="utf-8", errors="ignore"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        data[k.strip()] = v.strip()
    return data


root_env = read_env(os.path.join(ROOT, ".env"))
pg_pass = root_env.get("PGPASSWORD", "")
mpwa_pass = root_env.get("MPWA_DB_PASS", "")

if not pg_pass or not mpwa_pass:
    sys.exit("ERROR: PGPASSWORD / MPWA_DB_PASS belum diisi di .env root")

defaults = {
    "panel/.env": {
        "PGHOST": "pg",
        "PGPORT": "5432",
        "PGUSER": "n8nuser",
        "PGPASSWORD": pg_pass,
        "PGDATABASE": "chatdb",
        "MPWA_MYSQL_HOST": "mpwa-db",
        "MPWA_MYSQL_PORT": "3306",
        "MPWA_MYSQL_USER": "mpwa",
        "MPWA_MYSQL_PASS": mpwa_pass,
        "MPWA_MYSQL_NAME": "mpwa",
        "MPWA_BASE": "http://mpwa-app",
        "MPWA_API_KEY": "local-dev-key",
    },
    "engine/.env": {
        "PGHOST": "pg",
        "PGPORT": "5432",
        "PGUSER": "n8nuser",
        "PGPASSWORD": pg_pass,
        "PGDATABASE": "chatdb",
        "MPWA_MYSQL_HOST": "mpwa-db",
        "MPWA_MYSQL_PORT": "3306",
        "MPWA_MYSQL_USER": "mpwa",
        "MPWA_MYSQL_PASS": mpwa_pass,
        "MPWA_MYSQL_NAME": "mpwa",
        "MPWA_BASE": "http://mpwa-app",
        "LITELLM_BASE": "http://litellm:4000",
    },
    "bridge/.env": {
        "PGHOST": "pg",
        "PGPORT": "5432",
        "PGUSER": "n8nuser",
        "PGPASSWORD": pg_pass,
        "PGDATABASE": "chatdb",
        "UMKM_ENGINE": "http://umkm-engine:8000",
        "MPWA_NODE": "http://mpwa-node:3100",
    },
    "mpwa/src/.env": {
        "DB_CONNECTION": "mysql",
        "DB_HOST": "mpwa-db",
        "DB_PORT": "3306",
        "DB_DATABASE": "mpwa",
        "DB_USERNAME": "mpwa",
        "DB_PASSWORD": mpwa_pass,
        "PORT_NODE": "3100",
        "WA_URL_SERVER": "http://mpwa-node:3100",
    },
}

for rel, kv in defaults.items():
    path = os.path.join(ROOT, rel)
    if not os.path.exists(path):
        print("skip (tidak ada):", rel)
        continue
    lines = open(path, encoding="utf-8", errors="ignore").read().splitlines()
    seen = set()
    out = []
    for line in lines:
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            k = k.strip()
            if k in kv and (v.strip() == "" or k in ("PGHOST", "MPWA_MYSQL_HOST", "DB_HOST", "UMKM_ENGINE", "MPWA_NODE")):
                out.append(f"{k}={kv[k]}")
                seen.add(k)
                continue
        out.append(line)
    for k, v in kv.items():
        if k not in seen and not any(l.startswith(k + "=") for l in out):
            out.append(f"{k}={v}")
    open(path, "w", encoding="utf-8").write("\n".join(out) + "\n")
    print("updated:", rel)
