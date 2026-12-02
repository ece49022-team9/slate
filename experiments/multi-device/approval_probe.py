import asyncio
import json
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).parent))
import probe
from probe import Slate, note, out, url, config


async def main() -> None:
    a, b = Slate("a"), Slate("b")
    report: dict = {}
    owner = httpx.AsyncClient(
        base_url=url, cookies={"slate_owner": config["owner_cookie"]}, timeout=60
    )
    try:
        await a.start()
        await b.start()
        report["b_turn"] = await b.turn("terminal")
        found = None
        deadline = time.time() + 300
        while time.time() < deadline and found is None:
            listed = (await owner.get("/api/owner/approvals")).json()["approvals"]
            found = listed[0] if listed else None
            if found is None:
                await asyncio.sleep(3)
        report["approval"] = found
        note("approval listed on the web", approval=found)
        if found is not None:
            await asyncio.sleep(5)
            answered = await owner.post(
                f"/api/owner/approvals/{found['request_id']}",
                json={"run_id": found["run_id"], "choice": "deny"},
                headers={"X-Slate-Request": "1"},
            )
            report["web_answer"] = [answered.status_code, answered.json()]
            note("answered on the web", status=answered.status_code)
            rid = found["request_id"]
            deadline = time.time() + 30
            while time.time() < deadline and not any(
                rid in line and "slate.approval:" in line and "pending" not in line
                for line in b.seen()
            ):
                await asyncio.sleep(1)
            report["b_approval_lines"] = [line for line in b.seen() if "slate.approval" in line or "approval" in line.lower()]
            report["a_approval_lines"] = [line for line in a.seen() if "slate.approval" in line or "approval" in line.lower()]
        report["a_turn"] = await a.turn("seven-plus-five")
        await asyncio.sleep(90)
        report["b_result"] = [line for line in b.seen() if "Background task done" in line]
        report["a_result"] = [line for line in a.seen() if "Background task done" in line]
        report["a_disconnects"] = [line for line in a.seen() if "slate.cloud: disconnected" in line]
        report["b_disconnects"] = [line for line in b.seen() if "slate.cloud: disconnected" in line]
    finally:
        for slate in (a, b):
            if slate.bench is not None:
                await slate.stop()
            slate.save()
        await owner.aclose()
        report["events"] = probe.events
        (out / "report.json").write_text(json.dumps(report, indent=1))
        print("wrote", out / "report.json")


asyncio.run(main())
