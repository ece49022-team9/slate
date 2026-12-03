import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from slate.tasks.ledger import AUDIT_KEPT, Ledger
from slate.tasks.routes import router
from slate.tasks.service import Tasks
from slate.tasks.store import FileStore, MemoryStore, open_audit_store


def decision(**fields):
    return {
        "tool": "browser_click",
        "label": "1d",
        "url": "finance.yahoo.com/quote/ANT/chart/",
        "decision": "passed",
        "reason": "",
        "session_id": "sess-1",
        "task_id": "hermes-task",
        "checked": True,
        "at": 1_800_000_000.0,
    } | fields


class SessionAgent:
    def __init__(self, session_id, script) -> None:
        self.session_id = session_id
        self.script = script
        self.run_id = None

    async def run(self, message, progress=None, **_):
        self.run_id = "run-1"
        return await self.script(progress)

    async def approve(self, run_id, request_id, choice):
        pass

    async def close(self):
        pass


class LedgerAuditTests(unittest.IsolatedAsyncioTestCase):
    async def test_audit_entries_stay_out_of_the_task_store(self):
        store, audits = MemoryStore(), MemoryStore()
        ledger = Ledger(store, audits=audits)
        await ledger.audit("sess-1", {"tool": "terminal", "decision": "passed"})
        self.assertEqual(await store.items(""), [])
        self.assertEqual(
            await ledger.audit_trail("sess-1"),
            [{"tool": "terminal", "decision": "passed"}],
        )

    async def test_audit_keeps_the_newest_entries_in_order(self):
        ledger = Ledger(MemoryStore(), audits=MemoryStore())
        await asyncio.gather(
            *(ledger.audit("s", {"n": n}) for n in range(AUDIT_KEPT + 7))
        )
        trail = await ledger.audit_trail("s")
        self.assertEqual(len(trail), AUDIT_KEPT)
        self.assertEqual(trail[-1], {"n": AUDIT_KEPT + 6})
        self.assertEqual(trail[0], {"n": 7})

    def test_the_audit_store_is_a_sibling_of_the_ledger(self):
        with tempfile.TemporaryDirectory() as folder:
            store = open_audit_store(f"file:{folder}/ledger.json")
            self.assertIsInstance(store, FileStore)
            self.assertEqual(store.path, Path(folder) / "ledger-audit.json")
        self.assertIsInstance(open_audit_store("memory"), MemoryStore)


class TaskAuditTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_decision_during_a_task_is_filed_under_that_task(self):
        tasks = None
        filed = {}

        async def script(progress):
            await progress({"type": "tool.started", "tool": "browser_click"})
            filed.update(await tasks.guarded(decision()))
            return "Looked at the chart."

        tasks = Tasks.in_memory(lambda: SessionAgent("sess-1", script))
        task = await tasks.ledger.accept(
            title="chart", request="look at the chart", read_only=True
        )
        await tasks.execute(task.id)
        self.assertEqual(filed["task_id"], task.id)
        self.assertIsNone(filed["turn_id"])
        [entry] = await tasks.ledger.audit_trail("sess-1")
        self.assertEqual(entry["label"], "1d")
        self.assertEqual(entry["decision"], "passed")
        self.assertEqual(entry["task_id"], task.id)

    async def test_a_decision_from_an_unknown_session_is_still_kept(self):
        tasks = Tasks.in_memory(lambda: None)
        entry = await tasks.guarded(decision(session_id="never-seen"))
        self.assertEqual((entry["task_id"], entry["turn_id"]), (None, None))
        self.assertEqual(len(await tasks.ledger.audit_trail("never-seen")), 1)


class RouteTests(unittest.TestCase):
    def setUp(self) -> None:
        app = FastAPI()
        app.include_router(router, prefix="/api")
        self.tasks = Tasks.in_memory(lambda: None)
        app.state.tasks = self.tasks
        self.client = TestClient(app)
        environment = patch.dict(os.environ, {"SLATE_AGENT_KEY": "agent-key"})
        environment.start()
        self.addCleanup(environment.stop)

    def post(self, body, key="agent-key"):
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        return self.client.post("/api/guard/decisions", json=body, headers=headers)

    def test_only_the_agent_key_may_log_a_decision(self):
        self.assertEqual(self.post(decision(), key=None).status_code, 401)
        self.assertEqual(self.post(decision(), key="device-token").status_code, 401)
        self.assertEqual(
            asyncio.run(self.tasks.ledger.audit_trail("sess-1")),
            [],
        )

    def test_a_logged_decision_lands_in_the_audit_trail(self):
        response = self.post(decision(decision="asked", label="Buy", reason="Click"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["recorded"])
        [entry] = asyncio.run(self.tasks.ledger.audit_trail("sess-1"))
        self.assertEqual(entry["decision"], "asked")
        self.assertEqual(entry["url"], "finance.yahoo.com/quote/ANT/chart/")

    def test_typed_text_fields_are_refused(self):
        response = self.post(decision(text="4242 4242 4242 4242"))
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.post(decision(decision="maybe")).status_code, 422)


if __name__ == "__main__":
    unittest.main()
