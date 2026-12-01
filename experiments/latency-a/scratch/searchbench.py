import json, os, sys, time, httpx
QS = ["Who won the most recent Super Bowl?", "Who won the most recent Formula One race?", "What was the final score of the last Indiana Pacers game?"]
key = os.environ["PARALLEL_API_KEY"]
with httpx.Client(timeout=60) as c:
    for mode in ("fast", "one-shot"):
        for q in QS:
            t = time.monotonic()
            r = c.post("https://api.parallel.ai/v1beta/search", headers={"x-api-key": key, "parallel-beta": "search-extract-2025-10-10"}, json={"objective": q, "search_queries": [q], "mode": mode, "max_results": 5})
            dt = time.monotonic() - t
            d = r.json()
            res = d.get("results") or []
            ex = " ".join((res[0].get("excerpts") or [])[:1])[:120] if res else str(d)[:200]
            print(f"{mode:8} {dt:5.2f}s {r.status_code} {len(res)} {q[:30]} | {ex}", flush=True)
