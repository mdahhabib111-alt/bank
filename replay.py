import asyncio, itertools, json, sys
import httpx

async def main(path, base="http://127.0.0.1:8000"):
    night = json.load(open(path, encoding="utf-8"))
    bad = 0
    async with httpx.AsyncClient(base_url=base, timeout=10) as c:
        async def send(d, delay):
            await asyncio.sleep(delay)
            return d, await c.post("/decide", json=d["event"])
        for wave, group in itertools.groupby(night["deliveries"], key=lambda d: d["wave"]):
            group = list(group)
            if wave == "seq":
                results = [await send(d, 0) for d in group]
            else:
                results = await asyncio.gather(*(send(d, i * 0.02) for i, d in enumerate(group)))
            for d, r in results:
                got, want = r.json(), d["body"]
                diff = {k: (v, got.get(k)) for k, v in want.items() if k != "explanation" and got.get(k) != v}
                if r.status_code != d["status"] or diff:
                    bad += 1
                    print("seq", d["event"].get("seq"), d["status"], r.status_code, "(expected, got):", diff)
    print("mismatched deliveries:", bad)

asyncio.run(main(*sys.argv[1:]))
