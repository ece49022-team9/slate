import asyncio
import os
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from fastapi.testclient import TestClient
from slate.app import app
from slate.tasks.records import Outcome, Task, tracked_state

CHANGE = {"X-Slate-Request": "1"}


def setUpModule():
    backends = patch("slate.voice.session.speech_backends", return_value={})
    backends.start()
    unittest.addModuleCleanup(backends.stop)


@contextmanager
def service():
    with (
        patch.dict(
            os.environ,
            {
                "SLATE_DEVICES": "memory",
                "SLATE_PUBLIC_URL": "",
            },
        ),
        TestClient(app, base_url="https://slate.test") as client,
    ):
        client.app.state.voice.weather = None
        yield client


def sign_in(client: TestClient) -> None:
    invite = asyncio.run(client.app.state.devices.invite())
    response = client.post(
        "/api/owner/session", json={"invite": invite}, headers=CHANGE
    )
    assert response.status_code == 204, response.text


class OwnerTasksTests(unittest.TestCase):
    def test_tracked_state_maps_all_task_states_to_four_tidr_states(self):
        self.assertEqual(tracked_state("accepted"), "pending")
        self.assertEqual(tracked_state("running"), "pending")
        self.assertEqual(
            tracked_state("finished", Outcome(kind="finished", summary="Sent.")),
            "successful",
        )
        self.assertEqual(
            tracked_state(
                "failed",
                Outcome(kind="failed", summary="Denied.", reason="approval_denied"),
            ),
            "failed",
        )
        self.assertEqual(
            tracked_state(
                "unverified",
                Outcome(kind="unverified", summary="No match.", reason="no_evidence"),
            ),
            "unverified",
        )
        self.assertEqual(
            tracked_state(
                "interrupted",
                Outcome(kind="interrupted", summary="Restarted.", reason="restart"),
            ),
            "failed",
        )
        self.assertEqual(
            tracked_state(
                "interrupted",
                Outcome(
                    kind="interrupted",
                    summary="Restarted after acting.",
                    reason="restart_after_action",
                ),
            ),
            "unverified",
        )
        sample = Task(
            id="t1",
            kind="background",
            title="Check weather",
            request="Check Purdue weather",
            read_only=True,
            state="running",
            created_at=100.0,
            updated_at=100.0,
            claim="c1",
            boot="b1",
            delivery_id="dt1",
        )
        self.assertEqual(sample.status, "pending")

    def test_owner_tasks_requires_owner_cookie(self):
        with service() as client:
            response = client.get("/api/owner/tasks")
            self.assertEqual(response.status_code, 401)

    def test_owner_tasks_returns_five_most_recent_with_verification_and_active(self):
        with service() as client:
            sign_in(client)
            empty = client.get("/api/owner/tasks")
            self.assertEqual(empty.status_code, 200)
            self.assertEqual(empty.json(), {"tasks": [], "active": []})

            ledger = client.app.state.tasks.ledger
            now = 1_700_000_000.0
            ledger.clock = lambda: now

            async def seed() -> list[str]:
                nonlocal now
                ids: list[str] = []
                specs = [
                    (
                        "Oldest check",
                        "Check old item",
                        True,
                        Outcome(kind="finished", summary="Oldest finished."),
                    ),
                    (
                        "Second oldest",
                        "Check second item",
                        True,
                        Outcome(
                            kind="failed",
                            summary="Second failed.",
                            reason="run_failed",
                        ),
                    ),
                    (
                        "Send status email",
                        "Email team the weekly update",
                        False,
                        Outcome(
                            kind="finished",
                            summary="Sent weekly update to team.",
                            evidence="message_id 4821",
                        ),
                    ),
                    (
                        "Book lab room",
                        "Reserve EE 206 for Friday",
                        False,
                        Outcome(
                            kind="failed",
                            summary="User declined booking.",
                            reason="approval_denied",
                        ),
                    ),
                    (
                        "Post build summary",
                        "Post build summary to Slack",
                        False,
                        Outcome(
                            kind="unverified",
                            summary="Attempted post.",
                            reason="no_evidence",
                        ),
                    ),
                    (
                        "Update hardware sheet",
                        "Write BOM row to sheet",
                        False,
                        Outcome(
                            kind="interrupted",
                            summary="Restarted after acting.",
                            reason="restart_after_action",
                        ),
                    ),
                    (
                        "Cancel draft order",
                        "Cancel draft parts order",
                        False,
                        Outcome(
                            kind="interrupted",
                            summary="Restarted before acting.",
                            reason="restart",
                        ),
                    ),
                ]
                for title, req, read_only, outcome in specs:
                    now += 10.0
                    task = await ledger.accept(
                        title=title, request=req, read_only=read_only
                    )
                    now += 5.0
                    await ledger.begin(task.id)
                    now += 5.0
                    await ledger.finish(task.id, outcome)
                    ids.append(task.id)
                now += 10.0
                active_task = await ledger.accept(
                    title="Research IMU noise",
                    request="Look up ICM-42688 noise density",
                    read_only=True,
                )
                await ledger.begin(active_task.id)
                return ids

            seeded_ids = asyncio.run(seed())
            response = client.get("/api/owner/tasks")
            self.assertEqual(response.status_code, 200)
            payload = response.json()

            self.assertEqual(len(payload["tasks"]), 5)
            self.assertEqual(
                [item["id"] for item in payload["tasks"]],
                list(reversed(seeded_ids[2:])),
            )
            statuses = [item["status"] for item in payload["tasks"]]
            self.assertEqual(
                statuses,
                ["failed", "unverified", "unverified", "failed", "successful"],
            )
            self.assertIn(
                "Interrupted before completion",
                payload["tasks"][0]["verification"]["result"],
            )
            self.assertIn(
                "Outcome could not be verified",
                payload["tasks"][1]["verification"]["result"],
            )
            self.assertIn(
                "Outcome unverified",
                payload["tasks"][2]["verification"]["result"],
            )
            self.assertIn(
                "declined",
                payload["tasks"][3]["verification"]["result"].lower(),
            )
            self.assertIn(
                "message_id 4821",
                payload["tasks"][4]["verification"]["result"],
            )
            self.assertEqual(
                payload["tasks"][4]["verification"]["evidence"], "message_id 4821"
            )
            self.assertEqual(len(payload["active"]), 1)
            self.assertEqual(payload["active"][0]["status"], "pending")
            self.assertEqual(payload["active"][0]["title"], "Research IMU noise")

    def test_save_outcome_publishes_tasks_event(self):
        with service() as client:
            published: list[dict] = []

            async def run_check():
                async with client.app.state.events.subscribe() as queue:
                    task = await client.app.state.tasks.ledger.accept(
                        title="Notify check",
                        request="Check notifications",
                        read_only=True,
                    )
                    await client.app.state.tasks.save_outcome(
                        task.id, Outcome(kind="finished", summary="Checked.")
                    )
                    published.append(await asyncio.wait_for(queue.get(), timeout=1.0))

            asyncio.run(run_check())
            self.assertEqual(published, [{"type": "tasks"}])
