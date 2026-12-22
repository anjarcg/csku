import asyncio, sys
sys.path.insert(0, "/app")
from app.main import cari_data_toko

async def main():
    for q in ["katanya", "ada", "disini", "sandal"]:
        r = await cari_data_toko("6289675443679", q)
        print("=== KUERI:", q, "len=", len(r or ""))
        print((r or "")[:300])
        print()

asyncio.run(main())
