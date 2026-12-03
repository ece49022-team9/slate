import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from time import monotonic_ns
from unittest.mock import AsyncMock, Mock, patch

import httpx
from slate.agent import runtime as agent_runtime
from slate.agent.agent import INSTRUCTIONS, Agent
from slate.board import ROOT
from slate.tasks.service import TASK_INSTRUCTIONS
from slate.voice.session import Hello, VoiceSession, reads_only, tool_fields
from slate.voice.turn import Turn

MODEL = "gpt-6.1-sol"
PROVIDER = "openai-codex"


def completed(**fields) -> dict:
    return {
        "run_id": "run-a",
        "status": "completed",
        "runtime": {"model": MODEL, "provider": PROVIDER},
        "output": "The task is finished.",
        **fields,
    }


def events(*payloads: dict) -> bytes:
    return b"".join(
        f"id: {event.get('seq', index)}\ndata: {json.dumps(event)}\n\n".encode()
        for index, event in enumerate(payloads)
    )


class EventStream(httpx.AsyncByteStream):
    def __init__(
        self,
        content: bytes = b"",
        *,
        disconnected: bool = False,
        blocked: asyncio.Event | None = None,
    ) -> None:
        self.content = content
        self.disconnected = disconnected
        self.blocked = blocked
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        if self.content:
            yield self.content
        if self.disconnected:
            raise httpx.ReadError("Event connection lost")
        if self.blocked:
            self.blocked.set()
            await asyncio.Future()

    async def aclose(self) -> None:
        self.closed = True


class AgentContractTests(unittest.IsolatedAsyncioTestCase):
    def agent(
        self,
        handler: Callable,
        *,
        session_id: str | None = "session-a",
    ) -> Agent:
        client = httpx.AsyncClient(
            base_url="http://hermes.test", transport=httpx.MockTransport(handler)
        )
        agent = Agent(
            client=client, session_id=session_id, model=MODEL, provider=PROVIDER
        )
        self.addAsyncCleanup(agent.close)
        return agent

    async def test_unphased_deltas_only_emit_a_verified_complete_answer(self):
        progress = AsyncMock()
        admitted = []

        def handle(request):
            if request.url.path == "/v1/runs":
                admitted.append(json.loads(request.content))
                return httpx.Response(202, json={"run_id": "run-a"})
            if request.url.path.endswith("/events"):
                return httpx.Response(
                    200,
                    content=events(
                        {"event": "message.delta", "delta": "I'll use tools."},
                        {"event": "message.interim", "text": "I'll use tools."},
                        {"event": "tool.started", "tool": "slate_device"},
                        {"event": "message.delta", "delta": "Device changed."},
                        {"event": "run.completed", "output": "Unverified stream"},
                    ),
                )
            return httpx.Response(200, json=completed(output="Device changed."))

        agent = self.agent(handle)
        self.assertEqual(
            await agent.run("Adjust it", progress, device_context="scope=current"),
            "Device changed.",
        )
        replies = [
            call.args[0]
            for call in progress.await_args_list
            if call.args[0]["type"] in ("reply.delta", "answer.complete")
        ]
        self.assertEqual(
            replies, [{"type": "answer.complete", "text": "Device changed."}]
        )
        self.assertEqual(admitted[0]["input"], "Adjust it")
        self.assertTrue(admitted[0]["instructions"].endswith("scope=current"))
        await agent.run("Another turn")
        self.assertTrue(admitted[1]["instructions"].startswith(agent.instructions))
        self.assertIn("Current local date and time: ", admitted[1]["instructions"])
        self.assertNotIn("scope=current", admitted[1]["instructions"])
        self.assertNotIn("scope=current", repr(agent.timings))

    async def test_failed_run_with_deltas_cannot_emit_a_complete_answer(self):
        progress = AsyncMock()

        def handle(request):
            if request.url.path == "/v1/runs":
                return httpx.Response(202, json={"run_id": "run-a"})
            if request.url.path.endswith("/events"):
                return httpx.Response(
                    200, content=events({"event": "message.delta", "delta": "Partial"})
                )
            if request.url.path.endswith("/stop"):
                return httpx.Response(200, json={})
            return httpx.Response(200, json=completed(status="failed"))

        agent = self.agent(handle)
        with self.assertRaises(RuntimeError):
            await agent.run("Change it", progress)
        self.assertFalse(
            any(
                call.args[0]["type"] in ("reply.delta", "answer.complete")
                for call in progress.await_args_list
            )
        )

    async def test_timings_count_only_visible_deltas_and_keep_first_observations(self):
        snapshots = []
        subscription = 0

        async def progress(event):
            if "seq" in event:
                snapshots.append((event["seq"], agent.timings))

        def handle(request):
            nonlocal subscription
            if request.url.path == "/v1/runs":
                return httpx.Response(202, json={"run_id": "run-a"})
            if request.url.path.endswith("/events"):
                subscription += 1
                return httpx.Response(
                    200,
                    content=events(
                        {"event": "tool.started", "seq": 0},
                        {"event": "reasoning.delta", "seq": 1, "delta": "Private"},
                        {"event": "message.interim", "seq": 2, "text": "Working"},
                        {"event": "message.delta", "seq": 3, "delta": ""},
                        {"event": "message.delta", "seq": 4, "delta": " "},
                        {"event": "message.delta", "seq": 5, "delta": {"text": "Bad"}},
                        {"event": "message.delta", "seq": 6, "delta": "Hello"},
                        {"event": "message.delta", "seq": 7, "delta": " again"},
                        {"event": "run.completed", "seq": 8, "output": "Final"},
                    )
                    if subscription == 1
                    else events(
                        {"event": "run.completed", "seq": 0, "output": "Final"}
                    ),
                )
            return httpx.Response(200, json=completed())

        agent = self.agent(handle)
        await agent.lock.acquire()
        running = asyncio.create_task(agent.run("Hello", progress))
        await asyncio.sleep(0)
        unlocked = monotonic_ns()
        agent.lock.release()
        await running
        measured = agent.timings
        self.assertLessEqual(measured["requested"], unlocked)
        self.assertLessEqual(unlocked, measured["lock_acquired"])
        self.assertEqual(
            list(measured),
            [
                "requested",
                "lock_acquired",
                "session_ready",
                "admitted",
                "first_event",
                "first_text",
                "last_text",
                "terminal",
                "completed",
            ],
        )
        self.assertTrue(all(isinstance(value, int) for value in measured.values()))
        self.assertEqual(list(measured.values()), sorted(measured.values()))
        self.assertTrue(all("first_text" not in values for _, values in snapshots[:6]))
        self.assertEqual(measured["first_event"], snapshots[0][1]["first_event"])
        self.assertEqual(measured["first_text"], snapshots[6][1]["first_text"])
        self.assertEqual(measured["last_text"], snapshots[7][1]["last_text"])
        self.assertGreater(measured["last_text"], measured["first_text"])
        self.assertEqual(measured["terminal"], snapshots[8][1]["terminal"])
        measured.clear()
        self.assertIn("completed", agent.timings)
        await agent.run("Again")
        self.assertNotIn("first_text", agent.timings)
        self.assertNotIn("last_text", agent.timings)

    async def test_polled_terminal_without_stream_text_does_not_fabricate_ttft(self):
        def handle(request):
            if request.url.path == "/v1/runs":
                return httpx.Response(202, json={"run_id": "run-a"})
            if request.url.path.endswith("/events"):
                return httpx.Response(200, content=b": no events\n\n")
            return httpx.Response(200, json=completed())

        agent = self.agent(handle)
        await agent.run("Hello")
        self.assertIn("terminal", agent.timings)
        self.assertIn("completed", agent.timings)
        self.assertNotIn("first_event", agent.timings)
        self.assertNotIn("first_text", agent.timings)

    async def test_lost_creation_ack_retries_same_work_and_new_turn_has_new_key(self):
        admitted: dict[str, str] = {}
        attempts: list[tuple[str, dict]] = []

        def handle(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path == "/v1/runs":
                key = request.headers["Idempotency-Key"]
                attempts.append((key, json.loads(request.content)))
                admitted.setdefault(key, f"run-{len(admitted)}")
                if len(attempts) == 1:
                    raise httpx.ReadError("Acknowledgment lost", request=request)
                return httpx.Response(202, json={"run_id": admitted[key]})
            if request.url.path.endswith("/events"):
                return httpx.Response(200, content=b": stream closed\n\n")
            if request.method == "GET":
                return httpx.Response(200, json=completed())
            self.fail(f"Unexpected request: {request.method} {request.url.path}")

        agent = self.agent(handle)
        self.assertEqual(await agent.run("Open the dashboard"), "The task is finished.")
        self.assertEqual(await agent.run("Read the heading"), "The task is finished.")
        self.assertEqual(len(admitted), 2)
        self.assertEqual(len(attempts), 3)
        self.assertEqual(attempts[0], attempts[1])
        self.assertNotEqual(attempts[1][0], attempts[2][0])
        self.assertEqual(attempts[0][1]["provider"], PROVIDER)
        self.assertEqual(attempts[0][1]["model"], MODEL)

    async def test_cancel_during_admission_recovers_receipt_and_stops_accepted_run(
        self,
    ):
        accepted = asyncio.Event()
        receipt = asyncio.Event()
        stopped = []
        attempts = []

        async def handle(request):
            if request.url.path == "/v1/runs":
                attempts.append(request.headers["Idempotency-Key"])
                accepted.set()
                await receipt.wait()
                return httpx.Response(202, json={"run_id": "run-a"})
            if request.url.path.endswith("/stop"):
                stopped.append(request.url.path)
                return httpx.Response(200, json={})
            self.fail(f"Unexpected request: {request.url.path}")

        agent = self.agent(handle)
        running = asyncio.create_task(agent.run("Apply the synthetic test setting"))
        self.addAsyncCleanup(self.cancel_task, running)
        await asyncio.wait_for(accepted.wait(), 1)
        running.cancel()
        receipt.set()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(running, 2)
        self.assertEqual(stopped, ["/v1/runs/run-a/stop"])
        self.assertEqual(len(attempts), 1)
        self.assertIsNone(agent.run_id)
        self.assertIn("admitted", agent.timings)
        self.assertIn("completed", agent.timings)
        self.assertNotIn("first_text", agent.timings)

    async def test_cancel_recovers_stalled_receipt_with_same_key(self):
        accepted = asyncio.Event()
        attempts = []
        stopped = []

        async def handle(request):
            if request.url.path == "/v1/runs":
                attempts.append(
                    (request.headers["Idempotency-Key"], json.loads(request.content))
                )
                if len(attempts) == 1:
                    accepted.set()
                    await asyncio.Future()
                return httpx.Response(202, json={"run_id": "run-a"})
            if request.url.path.endswith("/stop"):
                stopped.append(request.url.path)
                return httpx.Response(200, json={})
            self.fail(f"Unexpected request: {request.url.path}")

        agent = self.agent(handle)
        running = asyncio.create_task(agent.run("Apply the synthetic test setting"))
        self.addAsyncCleanup(self.cancel_task, running)
        await asyncio.wait_for(accepted.wait(), 1)
        running.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(running, 7)
        self.assertEqual(stopped, ["/v1/runs/run-a/stop"])
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])
        self.assertIsNone(agent.run_id)

    async def test_new_agents_create_unique_sessions_and_keep_their_own_history(self):
        titles: list[str] = []
        run_sessions: list[str] = []

        def handle(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/sessions":
                titles.append(json.loads(request.content)["title"])
                return httpx.Response(
                    201, json={"session": {"id": f"session-{len(titles)}"}}
                )
            if request.url.path == "/v1/runs":
                run_sessions.append(json.loads(request.content)["session_id"])
                return httpx.Response(202, json={"run_id": "run-a"})
            if request.url.path.endswith("/events"):
                return httpx.Response(200, content=b": stream closed\n\n")
            return httpx.Response(200, json=completed())

        first = self.agent(handle, session_id=None)
        second = self.agent(handle, session_id=None)
        await first.run("First conversation")
        await second.run("Another conversation")
        await first.run("Continue my conversation")
        self.assertEqual(len(titles), 2)
        self.assertNotEqual(titles[0], titles[1])
        self.assertEqual(run_sessions, ["session-1", "session-2", "session-1"])

    async def test_commentary_is_progress_and_only_final_status_output_is_spoken(self):
        progress = AsyncMock()
        content = events(
            {"event": "tool.started", "seq": 0, "tool": "browser_navigate"},
            {"event": "assistant.message", "seq": 1, "text": "Still looking."},
            {"event": "run.completed", "seq": 2, "output": "Stream text."},
        )

        def handle(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/runs":
                return httpx.Response(202, json={"run_id": "run-a"})
            if request.url.path.endswith("/events"):
                return httpx.Response(200, content=content)
            return httpx.Response(
                200, json=completed(output="  The heading is Slate.  ")
            )

        agent = self.agent(handle)
        self.assertEqual(
            await agent.run("Read the heading", progress), "The heading is Slate."
        )
        self.assertEqual(
            [call.args[0]["type"] for call in progress.await_args_list],
            ["tool.started", "assistant.message", "run.completed", "answer.complete"],
        )
        self.assertEqual(agent.last_run["output"], "  The heading is Slate.  ")

    async def test_disconnected_events_resume_same_run_and_ignore_replay_duplicates(
        self,
    ):
        progress = AsyncMock()
        subscriptions: list[httpx.Request] = []
        creation: list[httpx.Request] = []
        statuses = 0
        first = {"event": "tool.started", "seq": 0, "tool": "browser_navigate"}
        second = {"event": "tool.completed", "seq": 1, "tool": "browser_navigate"}

        def handle(request: httpx.Request) -> httpx.Response:
            nonlocal statuses
            if request.url.path == "/v1/runs":
                creation.append(request)
                return httpx.Response(202, json={"run_id": "run-a"})
            if request.url.path.endswith("/events"):
                subscriptions.append(request)
                stream = (
                    EventStream(events(first), disconnected=True)
                    if len(subscriptions) == 1
                    else EventStream(events(first, second))
                )
                return httpx.Response(200, stream=stream)
            statuses += 1
            return httpx.Response(
                200, json=completed(status="running") if statuses == 1 else completed()
            )

        agent = self.agent(handle)
        self.assertEqual(
            await agent.run("Open the dashboard", progress), "The task is finished."
        )
        self.assertEqual(len(creation), 1)
        self.assertEqual(len(subscriptions), 2)
        self.assertEqual(subscriptions[1].headers["Last-Event-ID"], "0")
        self.assertEqual(
            [request.url.path for request in subscriptions],
            ["/v1/runs/run-a/events", "/v1/runs/run-a/events"],
        )
        self.assertEqual(
            [
                call.args[0]["seq"]
                for call in progress.await_args_list
                if "seq" in call.args[0]
            ],
            [0, 1],
        )

    async def test_server_route_mismatch_is_rejected_and_remote_run_is_stopped(self):
        for runtime in (
            {"model": "another-model", "provider": PROVIDER},
            {"model": MODEL, "provider": "another-provider"},
            {},
        ):
            with self.subTest(runtime=runtime):
                stopped: list[str] = []

                def handle(
                    request: httpx.Request, runtime=runtime, stopped=stopped
                ) -> httpx.Response:
                    if request.url.path == "/v1/runs":
                        return httpx.Response(202, json={"run_id": "run-a"})
                    if request.url.path.endswith("/events"):
                        return httpx.Response(200, content=b": stream closed\n\n")
                    if request.url.path.endswith("/stop"):
                        stopped.append(request.url.path)
                        return httpx.Response(200, json={})
                    return httpx.Response(200, json=completed(runtime=runtime))

                agent = self.agent(handle)
                with self.assertRaisesRegex(RuntimeError, "changed the model route"):
                    await agent.run("Open the dashboard")
                self.assertEqual(stopped, ["/v1/runs/run-a/stop"])
                self.assertIsNone(agent.run_id)

    async def test_failed_or_cancelled_run_cannot_return_partial_speech(self):
        for status in ("failed", "cancelled", "interrupted"):
            with self.subTest(status=status):
                stopped: list[str] = []

                def handle(
                    request: httpx.Request, status=status, stopped=stopped
                ) -> httpx.Response:
                    if request.url.path == "/v1/runs":
                        return httpx.Response(202, json={"run_id": "run-a"})
                    if request.url.path.endswith("/events"):
                        return httpx.Response(200, content=b": stream closed\n\n")
                    if request.url.path.endswith("/stop"):
                        stopped.append(request.url.path)
                        return httpx.Response(200, json={})
                    return httpx.Response(
                        200, json=completed(status=status, error="Browser failed")
                    )

                agent = self.agent(handle)
                with self.assertRaisesRegex(RuntimeError, f"{status}: Browser failed"):
                    async with asyncio.timeout(2):
                        await agent.run("Open the dashboard")
                self.assertEqual(stopped, ["/v1/runs/run-a/stop"])
                self.assertIsNone(agent.run_id)

    async def test_empty_completed_output_cannot_fall_back_to_commentary(self):
        stopped: list[str] = []

        def handle(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/runs":
                return httpx.Response(202, json={"run_id": "run-a"})
            if request.url.path.endswith("/events"):
                return httpx.Response(
                    200,
                    content=events({"event": "assistant.message", "text": "Looking."}),
                )
            if request.url.path.endswith("/stop"):
                stopped.append(request.url.path)
                return httpx.Response(200, json={})
            return httpx.Response(200, json=completed(output=" \n "))

        agent = self.agent(handle)
        with self.assertRaisesRegex(RuntimeError, "without a spoken reply"):
            await agent.run("Open the dashboard")
        self.assertEqual(stopped, ["/v1/runs/run-a/stop"])

    async def test_cancel_stops_remote_run_and_bounds_unresponsive_stop(self):
        entered = asyncio.Event()
        stop_entered = asyncio.Event()
        stream = EventStream(blocked=entered)
        stopped: list[str] = []

        async def handle(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/runs":
                return httpx.Response(202, json={"run_id": "run-a"})
            if request.url.path.endswith("/events"):
                return httpx.Response(200, stream=stream)
            if request.url.path.endswith("/stop"):
                stopped.append(request.url.path)
                stop_entered.set()
                await asyncio.Future()
            self.fail(f"Unexpected request: {request.method} {request.url.path}")

        agent = self.agent(handle)
        run = asyncio.create_task(agent.run("Open the dashboard"))
        self.addAsyncCleanup(self.cancel_task, run)
        await asyncio.wait_for(entered.wait(), 1)
        run.cancel()
        await asyncio.wait_for(stop_entered.wait(), 1)
        with self.assertLogs("slate.agent", level="ERROR"):
            with self.assertRaises(asyncio.CancelledError):
                async with asyncio.timeout(6):
                    await run
        self.assertEqual(stopped, ["/v1/runs/run-a/stop"])
        self.assertIsNone(agent.run_id)
        self.assertTrue(stream.closed)

    @staticmethod
    async def cancel_task(task: asyncio.Task) -> None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_approval_binds_exact_run_and_request_and_refuses_broad_grants(self):
        approvals: list[tuple[str, dict]] = []

        def handle(request: httpx.Request) -> httpx.Response:
            approvals.append((request.url.path, json.loads(request.content)))
            return httpx.Response(200, json={"resolved": 1})

        agent = self.agent(handle)
        agent.run_id = "run-a"
        for run_id, request_id, choice in (
            ("run-b", "approval-a", "once"),
            ("run-a", "", "once"),
            ("run-a", "approval-a", "always"),
            ("run-a", "approval-a", "session"),
            ("run-a", "approval-a", "allow"),
        ):
            with self.subTest(run_id=run_id, request_id=request_id, choice=choice):
                with self.assertRaises(ValueError):
                    await agent.approve(run_id, request_id, choice)
        self.assertEqual(approvals, [])
        await agent.approve("run-a", "approval-a", "once")
        await agent.approve("run-a", "approval-b", "deny")
        self.assertEqual(
            approvals,
            [
                (
                    "/v1/runs/run-a/approval",
                    {"request_id": "approval-a", "choice": "once"},
                ),
                (
                    "/v1/runs/run-a/approval",
                    {"request_id": "approval-b", "choice": "deny"},
                ),
            ],
        )
        agent.run_id = None
        with self.assertRaises(ValueError):
            await agent.approve("run-a", "approval-a", "once")
        self.assertEqual(len(approvals), 2)

    async def test_approval_rejection_is_reported_without_retrying_or_widening_scope(
        self,
    ):
        approvals: list[dict] = []

        def handle(request: httpx.Request) -> httpx.Response:
            approvals.append(json.loads(request.content))
            return httpx.Response(409, json={"error": {"code": "approval_not_pending"}})

        agent = self.agent(handle)
        agent.run_id = "run-a"
        with self.assertRaises(httpx.HTTPStatusError):
            await agent.approve("run-a", "stale-request", "once")
        self.assertEqual(approvals, [{"request_id": "stale-request", "choice": "once"}])


class AgentRuntimeTests(unittest.TestCase):
    def test_profile_disables_execution_guidance(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(agent_runtime, "PROFILE", Path(directory)),
            patch.object(agent_runtime, "install_guard"),
        ):
            agent_runtime.write_profile("test-key")
            config = json.loads((Path(directory) / "config.yaml").read_text())
        self.assertIs(config["agent"]["execution_guidance"], False)
        self.assertIn("mcp-slate-device", config["platform_toolsets"]["api_server"])

    def test_web_search_goes_through_parallel_only_with_its_key(self):
        with patch.dict("os.environ", {}, clear=True):
            untouched = {"agent": {}}
            agent_runtime.configure_tools(untouched)
            self.assertNotIn("web", untouched)
            self.assertEqual(agent_runtime.search_environment(), {})
        with patch.dict("os.environ", {"PARALLEL_API_KEY": "k"}, clear=True):
            config = {"web": {"extract_backend": "firecrawl"}}
            agent_runtime.configure_tools(config)
            agent_runtime.configure_tools(config)
            self.assertEqual(
                config["web"],
                {
                    "extract_backend": "firecrawl",
                    "search_backend": "parallel",
                    "keyless_rescue": False,
                },
            )
            self.assertEqual(
                agent_runtime.search_environment(),
                {"PARALLEL_SEARCH_MODE": "one-shot"},
            )

    def test_removing_the_search_key_restores_the_default_search(self):
        with patch.dict("os.environ", {}, clear=True):
            alone = {"web": {"search_backend": "parallel", "keyless_rescue": False}}
            agent_runtime.configure_tools(alone)
            self.assertNotIn("web", alone)
            shared = {"web": {"search_backend": "parallel", "extract_backend": "exa"}}
            agent_runtime.configure_tools(shared)
            self.assertEqual(shared["web"], {"extract_backend": "exa"})
            chosen = {"web": {"search_backend": "tavily"}}
            agent_runtime.configure_tools(chosen)
            self.assertEqual(chosen["web"], {"search_backend": "tavily"})

    def test_the_spoken_preamble_covers_web_search_only_when_hermes_searches(self):
        script = (
            "from slate.agent.agent import INSTRUCTIONS; "
            "start = INSTRUCTIONS.index('When a request needs'); "
            "print(INSTRUCTIONS[start:start + 120])"
        )
        base = {
            key: value for key, value in os.environ.items() if key != "PARALLEL_API_KEY"
        }
        base["PYTHONPATH"] = str(ROOT / "server")
        seen = {}
        for name, extra in (("native", {}), ("hermes", {"PARALLEL_API_KEY": "k"})):
            done = subprocess.run(
                [sys.executable, "-c", script],
                capture_output=True,
                text=True,
                check=True,
                env={**base, **extra},
            )
            seen[name] = done.stdout
        self.assertNotIn("look something up", seen["native"])
        self.assertIn("a tool to look something up", seen["hermes"])

    def test_device_mcp_config_preserves_credentials_and_other_servers(self):
        config = {
            "gateway": {"api_server": {"key": "existing-credential"}},
            "auth": {"adopt_external_logins": False},
            "platform_toolsets": {"api_server": ["memory", "browser"]},
            "mcp_servers": {
                "other": {"command": "other-program"},
                "slate-device": {"env": {"DEVICE_AUTH": "existing-device-credential"}},
            },
        }
        with patch.dict(
            "os.environ",
            {
                "SLATE_DEVICE_MODE": "monty",
                "MODAL_PROFILE": "slate-test",
                "SLATE_PUBLIC_URL": "https://slate.test",
            },
            clear=True,
        ):
            agent_runtime.configure_tools(config)
            agent_runtime.configure_tools(config)
        self.assertEqual(config["gateway"]["api_server"]["key"], "existing-credential")
        self.assertEqual(config["mcp_servers"]["other"], {"command": "other-program"})
        self.assertEqual(config["tools"]["tool_search"], {"enabled": "off"})
        self.assertEqual(
            config["platform_toolsets"]["api_server"], agent_runtime.TOOLSETS
        )
        self.assertEqual(config["terminal"], {"backend": "modal"})
        self.assertEqual(config["bot_desktop"], {"placement": "gateway"})
        self.assertEqual(
            config["plugins"]["enabled"],
            ["slate-guard", "slate-delegation", "slate-search"],
        )
        self.assertEqual(
            config["delegation"],
            {
                "max_concurrent_children": 4,
                "max_spawn_depth": 1,
                "subagent_auto_approve": False,
            },
        )
        device = config["mcp_servers"]["slate-device"]
        self.assertEqual(device["command"], sys.executable)
        self.assertEqual(device["args"], ["-m", "slate.agent.device_mcp"])
        self.assertEqual(
            device["env"],
            {
                "DEVICE_AUTH": "existing-device-credential",
                "SLATE_DEVICE_MODE": "monty",
                "SLATE_DEVICE_URL": "http://127.0.0.1:8000",
                "SLATE_PUBLIC_URL": "https://slate.test",
                "MODAL_PROFILE": "slate-test",
            },
        )

    def test_hermes_can_delegate_and_delegation_never_holds_speech(self):
        self.assertIn("delegation", agent_runtime.TOOLSETS)
        for tool in (
            "delegate_task",
            "mcp__slate_device__list_tasks",
            "mcp_slate_device_list_tasks",
            "browser_wait",
        ):
            self.assertTrue(reads_only(tool), tool)
        for tool in ("browser_click", "terminal", "send_message"):
            self.assertFalse(reads_only(tool), tool)
        self.assertEqual(
            tool_fields("delegate_task"), {"label": "Working on parts in parallel"}
        )
        self.assertEqual(
            tool_fields("mcp_slate_device_list_tasks"),
            {"label": "Checking on your tasks"},
        )

    def test_instructions_send_status_questions_to_the_ledger(self):
        for phrase in (
            "call list_tasks with the turn's scope",
            "answer only from what it returns",
            "never say something is done unless it shows finished",
            "run those lookups in parallel with delegate_task",
        ):
            self.assertIn(phrase, INSTRUCTIONS)
        for phrase in (
            "run them at once with one delegate_task call",
            "never in the background",
            "Name every part that failed or could not be reached",
            "never present partial results as complete",
        ):
            self.assertIn(phrase, TASK_INSTRUCTIONS)

    def test_profile_installs_the_plugin_that_joins_subagents_in_the_run(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(agent_runtime, "PROFILE", Path(directory)),
            patch.object(agent_runtime, "install_guard"),
        ):
            agent_runtime.write_profile("test-key")
            config = json.loads((Path(directory) / "config.yaml").read_text())
            plugin = Path(directory) / "plugins/slate-delegation"
            for name in ("plugin.yaml", "__init__.py"):
                self.assertEqual(
                    (plugin / name).read_text(),
                    (agent_runtime.DELEGATION / name).read_text(),
                )
        self.assertIn("slate-delegation", config["plugins"]["enabled"])
        self.assertIn("delegation", config["platform_toolsets"]["api_server"])
        self.assertIs(config["delegation"]["subagent_auto_approve"], False)

    def test_delegation_plugin_turns_detached_dispatch_into_a_joined_batch(self):
        def detached(origin_wake_sid, origin_session_history_delivery=False):
            return origin_wake_sid

        dispatch = types.SimpleNamespace(_resolve_async_wake_sid=detached)
        package = types.ModuleType("tools")
        package.delegate_tool_dispatch = dispatch
        spec = importlib.util.spec_from_file_location(
            "slate_delegation_plugin", agent_runtime.DELEGATION / "__init__.py"
        )
        module = importlib.util.module_from_spec(spec)
        with patch.dict(
            sys.modules, {"tools": package, "tools.delegate_tool_dispatch": dispatch}
        ):
            spec.loader.exec_module(module)
        self.assertEqual(
            dispatch._resolve_async_wake_sid("session-1", True), "session-1"
        )
        with self.assertLogs("slate.delegation", "INFO"):
            module.register(Mock())
        self.assertIsNone(dispatch._resolve_async_wake_sid("session-1", True))
        self.assertIsNone(dispatch._resolve_async_wake_sid("", False))

    @unittest.skipUnless(
        (agent_runtime.SOURCE / "tools/delegate_tool_dispatch.py").exists(),
        "pinned Hermes source is not installed",
    )
    def test_pinned_hermes_still_runs_a_batch_inline_when_no_wake_target(self):
        source = (agent_runtime.SOURCE / "tools/delegate_tool_dispatch.py").read_text()
        self.assertIn(
            "wake_sid = _resolve_async_wake_sid(batch.origin_wake_sid", source
        )
        self.assertIn(
            'if wake_sid is None:\n        logger.info("delegate_task: async delivery '
            "unsupported on this session runtime; running the batch synchronously",
            source,
        )


class VoiceSessionCleanupTests(unittest.IsolatedAsyncioTestCase):
    def session(self, agent) -> VoiceSession:
        with patch("slate.voice.session.create_agent", return_value=agent):
            return VoiceSession(Mock(), Hello(type="hello"))

    async def test_close_cancels_the_turn_and_releases_the_agent_once(self):
        session = self.session(Mock(close=AsyncMock()))
        running = asyncio.Event()

        async def reply() -> None:
            running.set()
            await asyncio.Future()

        session.turn = Turn()
        session.turn_task = session.spawn(reply())
        await asyncio.wait_for(running.wait(), 1)
        await session.close()
        await session.close()
        session.agent.close.assert_awaited_once()
        self.assertTrue(session.turn_task.cancelled())
        self.assertIsNone(session.turn)
        self.assertTrue(session.close_done.is_set())

    async def test_close_finishes_when_remote_agent_cleanup_fails(self):
        session = self.session(
            Mock(close=AsyncMock(side_effect=RuntimeError("remote cleanup failed")))
        )
        with self.assertRaisesRegex(RuntimeError, "remote cleanup failed"):
            await session.close()
        self.assertTrue(session.close_done.is_set())


if __name__ == "__main__":
    unittest.main()
