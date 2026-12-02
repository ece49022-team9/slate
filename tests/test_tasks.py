import asyncio
import logging
import os
import random
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from hypothesis import given, settings
from hypothesis import strategies as st
from slate.agent.device_mcp import build_server
from slate.home import Place
from slate.tasks import service as service_module
from slate.tasks import speech
from slate.tasks.judge import RunTrace, clipped, judge, shortfall
from slate.tasks.ledger import RERUNS, Ledger, LedgerError, MootError
from slate.tasks.records import SUMMARY_LIMIT, TERMINAL, Outcome
from slate.tasks.routes import router, step_label
from slate.tasks.service import Delivery, Scope, Tasks, described, when_text
from slate.tasks.store import CachedStore, MemoryStore


class Clock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def run(work):
    return asyncio.run(work)


class ScriptedAgent:
    def __init__(self, script) -> None:
        self.script = script
        self.run_id = None
        self.approvals = []
        self.closed = False
        self.messages = []

    async def run(self, message, progress=None, **_):
        self.messages.append(message)
        self.run_id = "run-" + str(id(self))
        return await self.script(self, progress)

    async def approve(self, run_id, request_id, choice):
        self.approvals.append((run_id, request_id, choice))

    async def close(self):
        self.closed = True


class Listener:
    def __init__(self, answers=None) -> None:
        self.closed = False
        self.heard: list[Delivery] = []
        self.cleared: list[str] = []
        self.answers = list(answers or [])
        self.counts: list[int] = []
        self.quiet = float("inf")

    def quiet_seconds(self) -> float:
        return self.quiet

    async def deliver(self, item: Delivery) -> str:
        self.heard.append(item)
        return self.answers.pop(0) if self.answers else "played"

    async def clear(self, request_id: str) -> bool:
        if self.closed:
            return False
        self.cleared.append(request_id)
        return True

    def background(self, running: int) -> None:
        self.counts.append(running)


async def settle(tasks: Tasks) -> None:
    for _ in range(200):
        await asyncio.sleep(0)
        if not tasks.running:
            break
    while tasks.running:
        await asyncio.gather(*tasks.running.values(), return_exceptions=True)
    await asyncio.sleep(0)


def answer(text):
    async def script(agent, progress):
        return text

    return script


def turn_scope(tasks: Tasks, notices: list | None = None) -> tuple[str, RunTrace]:
    trace = RunTrace()

    async def notice(kind, detail):
        if notices is not None:
            notices.append((kind, detail))

    tasks.open_scope("scope-1", Scope(kind="turn", trace=trace, notice=notice))
    return "scope-1", trace


operations = st.lists(
    st.tuples(
        st.sampled_from(["finish", "spoken", "wrong_spoken", "restart", "begin"]),
        st.integers(min_value=0, max_value=3),
        st.sampled_from(["finished", "failed", "interrupted", "unverified"]),
    ),
    max_size=30,
)


class LedgerProperties(unittest.TestCase):
    @settings(max_examples=150, deadline=None)
    @given(
        read_only=st.lists(st.booleans(), min_size=1, max_size=4),
        steps=operations,
    )
    def test_terminal_outcomes_are_final_and_spoken_needs_the_matching_receipt(
        self, read_only, steps
    ):
        async def scenario():
            store, clock = MemoryStore(), Clock()
            ledger = Ledger(store, boot="b0", clock=clock)
            ids = [
                (
                    await ledger.accept(
                        title=f"Task {index}", request="do it", read_only=flag
                    )
                ).id
                for index, flag in enumerate(read_only)
            ]
            first_end: dict[str, tuple] = {}
            boot = 0
            for action, which, kind in steps:
                task_id = ids[which % len(ids)]
                clock.now += 1
                before = await ledger.task(task_id)
                if action == "finish":
                    await ledger.finish(task_id, Outcome(kind=kind, summary="x"))
                elif action == "begin":
                    try:
                        await ledger.begin(task_id)
                    except LedgerError:
                        self.assertTrue(before.terminal)
                elif action == "spoken":
                    await ledger.mark_spoken(task_id, "d" + task_id + "-1")
                elif action == "wrong_spoken":
                    await ledger.mark_spoken(task_id, "d" + task_id + "x")
                elif action == "restart":
                    boot += 1
                    ledger = Ledger(store, boot=f"b{boot}", clock=clock)
                    await ledger.recover()
                after = await ledger.task(task_id)
                for each in await ledger.tasks():
                    if each.terminal:
                        end = (each.state, each.outcome)
                        first_end.setdefault(each.id, end)
                        self.assertEqual(first_end[each.id], end)
                    if each.spoken_at is not None:
                        self.assertIn(each.state, TERMINAL)
                if action == "wrong_spoken":
                    self.assertEqual(after.spoken_at, before.spoken_at)
                if action == "spoken" and not before.terminal:
                    self.assertIsNone(after.spoken_at)
            for each in await ledger.tasks():
                if each.state in ("accepted", "running"):
                    self.assertIsNone(each.outcome)

        run(scenario())

    @settings(max_examples=100, deadline=None)
    @given(
        read_only=st.lists(st.booleans(), min_size=1, max_size=5),
        started=st.lists(st.booleans(), min_size=5, max_size=5),
        restarts=st.integers(min_value=1, max_value=5),
    )
    def test_restart_interrupts_actions_and_reruns_only_read_only_work(
        self, read_only, started, restarts
    ):
        async def scenario():
            store = MemoryStore()
            ledger = Ledger(store, boot="b0", clock=Clock())
            tasks = []
            for index, flag in enumerate(read_only):
                task = await ledger.accept(title="T", request="r", read_only=flag)
                if started[index]:
                    task = await ledger.begin(task.id)
                tasks.append(task)
            rerun_count: dict[str, int] = {}
            for boot in range(1, restarts + 1):
                ledger = Ledger(store, boot=f"b{boot}", clock=Clock())
                for task in await ledger.recover():
                    self.assertTrue(task.read_only)
                    rerun_count[task.id] = rerun_count.get(task.id, 0) + 1
                    await ledger.begin(task.id)
            for original in tasks:
                final = await ledger.task(original.id)
                if not original.read_only:
                    self.assertEqual(final.state, "interrupted")
                    self.assertEqual(final.outcome.reason, "restart")
                    self.assertNotIn(original.id, rerun_count)
                else:
                    self.assertLessEqual(final.attempts, RERUNS + 1)
                    self.assertIn(final.state, ("running", "interrupted"))
                    if final.state == "interrupted":
                        self.assertGreater(final.attempts, RERUNS)

        run(scenario())

    @settings(max_examples=150, deadline=None)
    @given(
        every=st.one_of(st.none(), st.integers(min_value=60, max_value=600)),
        ticks=st.lists(st.integers(min_value=0, max_value=400), max_size=25),
        replicas=st.integers(min_value=1, max_value=3),
    )
    def test_each_job_occurrence_fires_exactly_once(self, every, ticks, replicas):
        async def scenario():
            store, clock = MemoryStore(), Clock()
            ledgers = [
                Ledger(store, boot=f"b{index}", clock=clock)
                for index in range(replicas)
            ]
            job = await ledgers[0].schedule(
                title="Check",
                request="r",
                read_only=True,
                at=clock.now + 100,
                every_seconds=every,
            )
            fired = []
            for step, tick in enumerate(ticks):
                clock.now += tick
                fired += await ledgers[step % replicas].fire_due()
                fired += await ledgers[(step + 1) % replicas].fire_due()
            ids = [task.id for task in fired]
            self.assertEqual(len(ids), len(set(ids)))
            stored = [task for task in await ledgers[0].tasks() if task.job_id]
            self.assertEqual(sorted(ids), sorted(task.id for task in stored))
            dues = [task.due_at for task in stored]
            self.assertEqual(len(dues), len(set(dues)))
            elapsed = clock.now - (job.next_at)
            if every is None:
                self.assertEqual(len(ids), 1 if elapsed >= 0 else 0)
            else:
                self.assertLessEqual(len(ids), max(0, int(elapsed // every) + 1))
                for due in dues:
                    self.assertLessEqual(due, clock.now)

        run(scenario())

    @settings(max_examples=300, deadline=None)
    @given(
        waits=st.lists(st.floats(min_value=0, max_value=30 * 86400), max_size=6),
        choice=st.sampled_from(["once", "deny", "always", "session", "yes", ""]),
    )
    def test_an_approval_waits_however_long_for_an_exact_choice(self, waits, choice):
        async def scenario():
            clock = Clock()
            ledger = Ledger(MemoryStore(), clock=clock)
            await ledger.open_approval(
                request_id="ask", run_id="run", command="send email"
            )
            claimed = None
            for wait in waits:
                clock.now += wait
                try:
                    claimed = await ledger.claim_decision(
                        "ask", "run", choice, "device"
                    )
                except MootError:
                    self.assertIsNotNone(claimed)
                except LedgerError:
                    self.assertNotIn(choice, ("once", "deny"))
                with self.assertRaises(MootError):
                    await ledger.claim_decision("ask", "other-run", "once", "device")
            final = await ledger.approval("ask")
            if claimed is not None:
                self.assertIn(choice, ("once", "deny"))
                self.assertEqual(final.state, "deciding")
            else:
                self.assertEqual(final.state, "pending")

        run(scenario())


class Hermes:
    def __init__(self, ended: list[bool], delay: float) -> None:
        self.run_id = "run"
        self.calls: list[tuple[str, bool]] = []
        self.ended = ended
        self.delay = delay

    async def approve(self, run_id, request_id, choice):
        self.calls.append((choice, self.ended[0]))
        await asyncio.sleep(self.delay)


class MootProperties(unittest.TestCase):
    @settings(max_examples=300, deadline=None)
    @given(
        steps=st.lists(
            st.one_of(
                st.tuples(st.just("answer"), st.sampled_from(["once", "deny"])),
                st.tuples(st.just("end"), st.just("")),
                st.tuples(st.just("race"), st.sampled_from(["once", "deny"])),
            ),
            min_size=1,
            max_size=8,
        ),
        delay=st.sampled_from([0, 0.001]),
    )
    def test_no_approval_ever_acts_after_its_task_ended(self, steps, delay):
        async def scenario():
            tasks = Tasks.in_memory(lambda: ScriptedAgent(idle))
            ended = [False]
            hermes = Hermes(ended, delay)
            trace = RunTrace()
            await tasks.requested(
                {"type": "approval.request", "run_id": "run", "request_id": "ask"},
                hermes,
                trace,
                None,
                "task-1",
                None,
            )
            answers = 0

            async def answer(choice: str) -> None:
                nonlocal answers
                answers += 1
                try:
                    await tasks.decide("ask", "run", choice, "device")
                except MootError:
                    pass

            async def end() -> None:
                await tasks.release(trace)
                ended[0] = True

            for kind, choice in steps:
                if kind == "answer":
                    await answer(choice)
                elif kind == "end":
                    await end()
                else:
                    await asyncio.gather(answer(choice), end())
            self.assertLessEqual(len(hermes.calls), 1)
            for _, after_end in hermes.calls:
                self.assertFalse(after_end)
            final = await tasks.ledger.approval("ask")
            moots = await tasks.ledger.moots()
            if hermes.calls:
                self.assertIn(final.state, ("approved", "denied"))
            else:
                self.assertIn(final.state, ("pending", "cancelled"))
            self.assertEqual(len(moots), answers - len(hermes.calls))
            for moot in moots:
                self.assertIn(
                    moot.state,
                    ("cancelled", "approved", "denied", "deciding", "unknown"),
                )

        logging.disable(logging.CRITICAL)
        try:
            run(scenario())
        finally:
            logging.disable(logging.NOTSET)


class Unanswered:
    run_id = "run"

    async def approve(self, run_id, request_id, choice):
        pass


async def clear_scenario(paths: list[str], mode: str) -> dict:
    clock = Clock()
    store = MemoryStore()
    old = Ledger(store, boot="old", clock=clock)
    for index, path in enumerate(paths):
        if path == "restart":
            await old.open_approval(
                request_id=f"r{index}", run_id="run", command="c", task_id=f"t{index}"
            )
    await old.heartbeat()
    clock.now += 60
    tasks = Tasks(Ledger(store, boot="new", clock=clock), lambda: ScriptedAgent(idle))
    tasks.clock = clock
    first = Listener()
    if mode != "away":
        tasks.connect(first)
    if mode == "drops":
        first.closed = True
    traces = {}
    for index, path in enumerate(paths):
        if path == "restart":
            continue
        trace = RunTrace(read_only=path == "read_only")
        traces[index] = trace
        await tasks.requested(
            {"type": "approval.request", "run_id": "run", "request_id": f"r{index}"},
            Unanswered(),
            trace,
            None,
            f"t{index}" if path == "run_ends" else None,
            f"turn{index}" if path != "run_ends" else None,
        )
    for index, path in enumerate(paths):
        request_id = f"r{index}"
        if path == "run_ends":
            tasks.live.pop(request_id, None)
            await tasks.cancel_approval(request_id, "run ended")
        elif path == "superseded":
            await tasks.release(traces[index])
        elif path == "answered":
            await tasks.decide(request_id, "run", "deny", "device")
            await tasks.release(traces[index])
        elif path == "read_only":
            await tasks.release(traces[index])
    await tasks.recover()
    second = Listener()
    tasks.connect(second)
    await tasks.deliver_all()
    await tasks.deliver_all()
    return {
        "first": list(first.cleared),
        "second": list(second.cleared),
        "states": {
            f"r{index}": (await tasks.ledger.approval(f"r{index}")).state
            for index in range(len(paths))
        },
    }


class ClearProperties(unittest.TestCase):
    @settings(max_examples=300, deadline=None)
    @given(
        paths=st.lists(
            st.sampled_from(
                ["run_ends", "superseded", "restart", "answered", "read_only"]
            ),
            min_size=1,
            max_size=5,
        ),
        mode=st.sampled_from(["connected", "away", "drops"]),
    )
    def test_every_unanswerable_approval_is_cleared_exactly_once(self, paths, mode):
        logging.disable(logging.CRITICAL)
        try:
            seen = run(clear_scenario(paths, mode))
        finally:
            logging.disable(logging.NOTSET)
        sent = seen["first"] + seen["second"]
        for index, path in enumerate(paths):
            request_id = f"r{index}"
            expected = 1 if path in ("run_ends", "superseded", "restart") else 0
            self.assertEqual(sent.count(request_id), expected, (path, mode, seen))
            if expected:
                self.assertEqual(seen["states"][request_id], "cancelled")
                if mode == "connected" and path != "restart":
                    self.assertIn(request_id, seen["first"])
                if mode in ("away", "drops"):
                    self.assertIn(request_id, seen["second"])


class SlowScan(MemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.scanning = asyncio.Event()
        self.release = asyncio.Event()

    async def items(self, prefix: str):
        found = await super().items(prefix)
        self.scanning.set()
        await self.release.wait()
        return found


class CacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_write_during_a_scan_is_never_lost_from_the_cache(self):
        inner = SlowScan()
        await inner.put("task/a", {"spoken": False})
        cache = CachedStore(inner, fresh_seconds=0)
        scan = asyncio.create_task(cache.items("task/"))
        await inner.scanning.wait()
        await cache.put("task/a", {"spoken": True})
        inner.release.set()
        await scan
        inner.scanning.clear()
        self.assertEqual(cache.snapshot["task/a"], {"spoken": True})
        cache.fresh_seconds = 60
        self.assertEqual(await cache.items("task/"), [("task/a", {"spoken": True})])


RECEIPT = "message id 4821 delivered to Sam"
noise = st.lists(
    st.tuples(
        st.sampled_from(["web_search", "terminal", "read_inbox", "execute_code"]),
        st.sampled_from(
            ["sunny and 70", '{"success": false, "reason": "rate limited"}', ""]
            + [RECEIPT]
        ),
        st.booleans(),
    ),
    max_size=4,
)


class ClipProperties(unittest.TestCase):
    @settings(max_examples=400, deadline=None)
    @given(
        st.lists(
            st.text(alphabet="abcdefghij ,", min_size=1, max_size=160).map(
                lambda words: " ".join(words.split()) or "x"
            ),
            min_size=1,
            max_size=12,
        ),
        st.lists(st.sampled_from([".", "!", "?", ""]), min_size=12, max_size=12),
    )
    def test_a_long_summary_ends_on_a_whole_sentence_or_says_it_was_cut(
        self, parts, marks
    ):
        text = " ".join(part + mark for part, mark in zip(parts, marks, strict=False))
        flat = " ".join(text.split())
        kept = clipped(text)
        self.assertLessEqual(len(kept), SUMMARY_LIMIT)
        if len(flat) <= SUMMARY_LIMIT:
            self.assertEqual(kept, flat)
        elif kept.endswith("..."):
            self.assertTrue(flat.startswith(kept[:-3]))
        else:
            self.assertTrue(flat.startswith(kept))
            self.assertIn(kept[-1], ".!?")
            self.assertEqual(flat[len(kept)], " ")
            self.assertGreaterEqual(len(kept), SUMMARY_LIMIT // 2)

    def test_a_long_comparison_keeps_its_last_whole_sentence(self):
        sentences = [
            f"Option {number} weighs {200 + number} grams and lasts {20 + number} "
            "hours on one charge."
            for number in range(1, 20)
        ]
        kept = clipped(" ".join(sentences))
        self.assertTrue(kept.endswith("hours on one charge."))
        self.assertLessEqual(len(kept), SUMMARY_LIMIT)
        self.assertGreater(len(kept), SUMMARY_LIMIT - 70)
        self.assertEqual(clipped("x" * 700), "x" * (SUMMARY_LIMIT - 3) + "...")


class DelegationJudgeTests(unittest.TestCase):
    def test_a_read_only_fan_out_is_judged_on_the_joined_results(self):
        trace = RunTrace(read_only=True)
        trace.tool_started("delegate_task")
        self.assertEqual(trace.running, 1)
        trace.tool_completed(
            "delegate_task",
            '{"results": [{"summary": "python.org title: Welcome to Python.org"}, '
            '{"summary": "nonexistent-slate-helper-check.invalid did not resolve"}]}',
            False,
        )
        trace.claim(
            "finished",
            "Python.org is up. The .invalid site could not be reached.",
            "Welcome to Python.org",
        )
        self.assertEqual(trace.decisions, [])
        outcome = judge(trace, status="completed", answer="Python.org is up.")
        self.assertEqual((outcome.kind, outcome.reason), ("finished", None))

    def test_two_fan_outs_at_once_crowd_nothing_without_approvals(self):
        trace = RunTrace(read_only=True)
        trace.tool_started("delegate_task")
        trace.tool_started("delegate_task")
        trace.tool_completed("delegate_task", "first batch: 3 prices found", False)
        trace.tool_completed("delegate_task", "second batch: 2 shops found", False)
        trace.claim("finished", "Found 3 prices.", "3 prices found")
        self.assertEqual(judge(trace, status="completed").kind, "finished")

    def test_an_action_a_subagent_took_is_never_reported_as_confirmed(self):
        trace = RunTrace(read_only=False)
        trace.tool_started("delegate_task")
        trace.approval_opened("req-1", "Send a message to Sam", "send_message")
        self.assertFalse(trace.decisions[0].crowded)
        trace.approval_closed("req-1", "approved")
        trace.tool_completed("delegate_task", "child: message sent, id 4471", False)
        trace.claim("finished", "Sent it.", "message sent, id 4471")
        outcome = judge(trace, status="completed")
        self.assertEqual(
            (outcome.kind, outcome.reason), ("unverified", "action_unpaired")
        )


class JudgeProperties(unittest.TestCase):
    @settings(max_examples=400, deadline=None)
    @given(
        before=noise,
        decision=st.sampled_from([None, "approved", "denied", "expired"]),
        action_ok=st.booleans(),
        action_says_receipt=st.booleans(),
        after=noise,
        quote=st.sampled_from([None, RECEIPT, "success", "made up receipt 99", ""]),
        status=st.sampled_from(["finished", "failed"]),
        read_only=st.booleans(),
        run_ok=st.booleans(),
    )
    def test_only_a_real_specific_receipt_makes_an_action_done(
        self,
        before,
        decision,
        action_ok,
        action_says_receipt,
        after,
        quote,
        status,
        read_only,
        run_ok,
    ):
        trace = RunTrace(read_only=read_only)
        for tool, preview, error in before:
            trace.tool_completed(tool, preview, error)
        acted = False
        if decision is not None:
            trace.approval_opened("ask", "send email to Sam")
            trace.approval_closed("ask", decision)
            if decision == "approved":
                acted = True
                trace.tool_completed(
                    "send_message",
                    RECEIPT if action_says_receipt else "queued",
                    not action_ok,
                )
        for tool, preview, error in after:
            trace.tool_completed(tool, preview, error)
        if quote is not None:
            trace.claim(status, "Sent to Sam.", quote)
        outcome = judge(
            trace,
            status="completed" if run_ok else "failed",
            answer="I sent it to Sam.",
        )
        readback = any(
            preview == RECEIPT and not error and tool in ("web_search", "read_inbox")
            for tool, preview, error in after
        )
        if outcome is not None and outcome.kind == "finished":
            self.assertTrue(run_ok)
            self.assertNotIn(decision, ("denied", "expired"))
            if acted:
                self.assertTrue(action_ok)
                self.assertEqual((quote, status), (RECEIPT, "finished"))
                self.assertTrue(action_says_receipt or readback)
            elif quote is not None:
                self.assertEqual(status, "finished")
                self.assertTrue(read_only or quote == RECEIPT)
            if not read_only:
                self.assertTrue(
                    (acted and action_says_receipt)
                    or any(
                        preview == RECEIPT
                        and not error
                        and tool in ("web_search", "read_inbox")
                        for tool, preview, error in (after if acted else before + after)
                    )
                )
        if acted:
            self.assertIsNotNone(outcome)
            if not run_ok:
                self.assertEqual(outcome.reason, "acted_then_failed")
        if (
            acted
            and run_ok
            and action_ok
            and action_says_receipt
            and quote == RECEIPT
            and status == "finished"
        ):
            self.assertEqual(outcome.kind, "finished")
        if decision in ("denied", "expired") and run_ok:
            if not read_only or quote is None or status == "finished":
                self.assertNotEqual(getattr(outcome, "kind", None), "finished")
                self.assertIsNotNone(outcome)
                if not read_only:
                    self.assertEqual(outcome.display, "unable_to_continue")

    def test_a_declined_action_reported_as_failed_cannot_continue(self):
        trace = RunTrace()
        trace.approval_opened("ask", "Click Donate")
        trace.approval_closed("ask", "expired")
        trace.claim("failed", "The click was denied.", "")
        outcome = judge(trace, status="completed")
        self.assertEqual(
            (outcome.reason, outcome.display),
            ("approval_expired", "unable_to_continue"),
        )

    def test_declining_a_later_step_after_an_allowed_one_cannot_continue(self):
        trace = RunTrace()
        trace.tool_started("browser_click")
        trace.approval_opened("one", 'Click "medium"', "browser_click")
        trace.approval_closed("one", "approved")
        trace.tool_completed("browser_click", "clicked medium", False)
        trace.tool_started("browser_click")
        trace.approval_opened("two", 'Click "submit order"', "browser_click")
        trace.approval_closed("two", "denied")
        trace.tool_completed("browser_click", "BLOCKED: declined", True)
        trace.claim("failed", "The form was filled but not sent.", "")
        outcome = judge(trace, status="completed", answer="It was blocked.")
        self.assertEqual(
            (outcome.kind, outcome.reason, outcome.display),
            ("failed", "approval_denied_partway", "unable_to_continue"),
        )
        said = speech.turn_result(outcome)
        self.assertIn("declined the next OK", said)
        self.assertIn("The form was filled but not sent.", said)
        self.assertNotIn("nothing was done", said)
        self.assertNotIn("Slate needs your OK", said)

    def test_a_denial_the_run_got_past_still_needs_its_report(self):
        trace = RunTrace()
        trace.approval_opened("one", "Click Donate")
        trace.approval_closed("one", "denied")
        trace.approval_opened("two", "Click Search")
        trace.approval_closed("two", "approved")
        trace.tool_completed("browser_click", "results", False)
        self.assertEqual(
            judge(trace, status="completed", answer="Here.").reason, "no_report"
        )

    @settings(max_examples=400, deadline=None)
    @given(
        states=st.lists(
            st.sampled_from(["approved", "denied", "expired", "cancelled"]),
            min_size=1,
            max_size=5,
        ),
        report=st.sampled_from([None, "finished", "failed"]),
        read_only=st.booleans(),
    )
    def test_a_run_stopped_by_a_declined_step_never_counts_as_done(
        self, states, report, read_only
    ):
        trace = RunTrace(read_only=read_only)
        if read_only:
            states = ["denied" for _ in states]
        for index, state in enumerate(states):
            trace.tool_started("browser_click")
            trace.approval_opened(f"ask-{index}", f"step {index}", "browser_click")
            trace.approval_closed(f"ask-{index}", state)
            trace.tool_completed(
                "browser_click",
                RECEIPT if state == "approved" else "BLOCKED: declined",
                state != "approved",
            )
        if report is not None:
            trace.claim(report, "Stopped.", RECEIPT)
        outcome = judge(trace, status="completed", answer="Stopped.")
        if states[-1] != "approved":
            self.assertIsNotNone(outcome)
            self.assertNotEqual(outcome.kind, "finished")
        if not read_only and states[-1] in ("denied", "expired"):
            self.assertEqual(outcome.display, "unable_to_continue")
            if "approved" in states:
                self.assertTrue(outcome.reason.endswith("_partway"))
                self.assertNotIn("nothing was done", speech.turn_result(outcome))

    def test_guard_approvals_are_named_by_their_reason(self):
        self.assertEqual(
            described(
                {
                    "command": "<browser_click> (plugin approval rule)",
                    "description": 'Click "donate" on donate.wikimedia.org',
                }
            ),
            'Click "donate" on donate.wikimedia.org',
        )
        self.assertEqual(described({"command": "rm -rf /x"}), "rm -rf /x")

    @settings(max_examples=400, deadline=None)
    @given(
        steps=st.lists(
            st.sampled_from(["start", "start_action", "finish", "approve"]), max_size=10
        )
    )
    def test_overlapping_tools_never_let_an_action_count_as_done(self, steps):
        trace = RunTrace()
        running = 0
        overlapped = False
        opened = approved = False
        for step in steps:
            if step == "start" or (step == "start_action" and not opened):
                trace.tool_started(
                    "browser_click" if step == "start_action" else "web_search"
                )
                running += 1
                if step == "start_action":
                    trace.approval_opened("ask", "click", "browser_click")
                    opened = True
            elif step == "approve" and opened and not approved:
                trace.approval_closed("ask", "approved")
                approved = True
            elif step == "finish" and running:
                trace.tool_completed("browser_click", RECEIPT, False)
                running -= 1
            if opened and trace.decisions[0].completion is None and running > 1:
                overlapped = True
        trace.claim("finished", "Done.", RECEIPT)
        outcome = judge(trace, status="completed")
        if overlapped and approved:
            self.assertNotEqual(outcome.kind, "finished")

    def test_an_agent_cannot_print_its_own_evidence_in_a_run_that_may_act(self):
        trace = RunTrace()
        trace.tool_completed("terminal", RECEIPT, False)
        trace.tool_completed("execute_code", RECEIPT, False)
        trace.claim("finished", "Sent.", RECEIPT)
        self.assertEqual(judge(trace, status="completed").kind, "unverified")
        reading = RunTrace(read_only=True)
        reading.tool_completed("web_search", "sunny and 70", False)
        reading.claim("finished", "Sunny.", "sunny and 70")
        self.assertEqual(judge(reading, status="completed").kind, "finished")

    def test_a_completion_from_a_different_tool_is_not_the_action(self):
        trace = RunTrace()
        trace.tool_started("browser_click")
        trace.approval_opened("ask", "click", "browser_click")
        trace.approval_closed("ask", "approved")
        trace.tool_completed("web_search", RECEIPT, False)
        trace.claim("finished", "Done.", RECEIPT)
        self.assertEqual(judge(trace, status="completed").reason, "action_unpaired")

    @settings(max_examples=300, deadline=None)
    @given(
        tool=st.sampled_from(["terminal", "execute_code", "process_manage"]),
        output=st.sampled_from([RECEIPT, "", "done"]),
        later=noise,
        quote=st.sampled_from([None, RECEIPT, "made up receipt 99"]),
    )
    def test_approved_terminal_or_code_is_spoken_as_unconfirmed(
        self, tool, output, later, quote
    ):
        trace = RunTrace()
        trace.tool_started(tool)
        trace.approval_opened("ask", "run it", tool)
        trace.approval_closed("ask", "approved")
        trace.tool_completed(tool, output, False)
        for name, preview, error in later:
            trace.tool_started(name)
            trace.tool_completed(name, preview, error)
        if quote is not None:
            trace.claim("finished", "Done.", quote)
        outcome = judge(trace, status="completed")
        readback = quote == RECEIPT and any(
            preview == RECEIPT and not error and name in ("web_search", "read_inbox")
            for name, preview, error in later
        )
        if readback:
            self.assertEqual(outcome.kind, "finished")
        else:
            self.assertEqual(
                (outcome.kind, outcome.reason), ("unverified", "unverifiable_action")
            )
            said = speech.turn_result(outcome)
            self.assertIn("could not confirm it", said)
            self.assertNotIn("didn't work", said)

    def test_approval_landing_after_the_tool_still_binds_its_receipt(self):
        trace = RunTrace()
        trace.approval_opened("ask", "send")
        trace.approval_closed("ask", "approved")
        trace.tool_completed("send_message", RECEIPT, False)
        trace.claim("finished", "Sent.", RECEIPT)
        self.assertEqual(judge(trace, status="completed").kind, "finished")

    def test_a_failed_run_is_a_failure_whatever_the_prose_says(self):
        trace = RunTrace()
        trace.claim("finished", "Sent it", "message id 42 sent")
        outcome = judge(trace, status="failed", answer="I sent it.", error="boom")
        self.assertEqual(outcome.kind, "failed")

    def test_unverified_is_spoken_as_failure(self):
        outcome = Outcome(kind="unverified", reason="no_evidence")
        said = speech.turn_result(outcome)
        self.assertIn("Check before trying again", said)
        self.assertEqual(outcome.display, "unsuccessful")

    def test_read_only_answer_without_actions_is_left_to_the_prose(self):
        self.assertIsNone(
            judge(RunTrace(read_only=True), status="completed", answer="Hi.")
        )


DEAD = (
    '{"success": false, "error": "net::ERR_NAME_NOT_RESOLVED at non-existent.invalid"}'
)
LOOKUPS = [
    "browser_navigate",
    "browser_snapshot",
    "browser_wait",
    "web_search",
    "run_python",
    "mcp__slate_device__get_weather",
    "memory",
    "web_extract",
    "device_show_text",
    "mcp__slate_device__report_outcome",
]


class ShortfallProperties(unittest.TestCase):
    def trace(self, steps):
        trace = RunTrace()
        for tool, preview, error in steps:
            trace.tool_started(tool)
            trace.tool_completed(tool, preview, error)
        return trace

    def test_a_dead_page_with_no_other_way_in_is_unsuccessful(self):
        outcome = shortfall(self.trace([("browser_navigate", DEAD, True)]))
        self.assertEqual(
            (outcome.kind, outcome.reason, outcome.display),
            ("failed", "tools_failed", "unsuccessful"),
        )
        self.assertIn("ERR_NAME_NOT_RESOLVED", outcome.summary)

    def test_a_snapshot_of_a_page_that_never_opened_is_not_a_result(self):
        trace = self.trace(
            [
                ("browser_navigate", DEAD, True),
                ("browser_snapshot", "about:blank", False),
                ("device_show_text", "shown", False),
                ("memory", "saved", False),
            ]
        )
        self.assertEqual(shortfall(trace).display, "unsuccessful")

    def test_a_retry_that_lands_keeps_the_turn_done(self):
        for steps in (
            [("browser_navigate", DEAD, True), ("browser_navigate", "Example", False)],
            [
                ("browser_navigate", DEAD, True),
                ("web_search", "6 am to midnight", False),
            ],
            [("run_python", "SyntaxError", True), ("run_python", "391", False)],
        ):
            self.assertIsNone(shortfall(self.trace(steps)), steps)

    def test_quick_answers_and_side_tools_never_fail_a_turn(self):
        self.assertIsNone(shortfall(RunTrace()))
        self.assertIsNone(shortfall(self.trace([("memory", "full", True)])))
        self.assertIsNone(
            shortfall(self.trace([("web_extract", "search-only backend", True)]))
        )

    def test_the_agents_own_report_wins(self):
        trace = self.trace([("browser_navigate", "Example Domain", False)])
        trace.claim("failed", "The page had no hours listed.", "")
        self.assertEqual(
            (shortfall(trace).reason, shortfall(trace).display),
            ("reported_failure", "unsuccessful"),
        )
        rescued = self.trace([("browser_navigate", DEAD, True)])
        rescued.claim("finished", "Found the hours another way.", "")
        self.assertIsNone(shortfall(rescued))

    def test_a_failed_device_step_alone_is_unsuccessful(self):
        trace = self.trace([("device_set_orb", "turn_expired", True)])
        self.assertEqual(shortfall(trace).display, "unsuccessful")

    @settings(max_examples=500, deadline=None)
    @given(
        steps=st.lists(
            st.tuples(
                st.sampled_from(LOOKUPS),
                st.sampled_from(["Example Domain", DEAD, ""]),
                st.booleans(),
            ),
            max_size=6,
        ),
        report=st.sampled_from([None, "finished", "failed"]),
    )
    def test_a_turn_fails_only_when_nothing_it_looked_up_landed(self, steps, report):
        trace = self.trace(steps)
        if report is not None:
            trace.claim(report, "Summary.", "")
        outcome = shortfall(trace)
        if report == "failed":
            self.assertEqual(outcome.reason, "reported_failure")
            return
        if report == "finished":
            self.assertIsNone(outcome)
            return
        side = ("memory", "web_extract", "report_outcome")
        work = [step for step in steps if not step[0].endswith(side)]
        primary = [step for step in work if not step[0].startswith("device_")]
        work = primary or work
        navigations = [step for step in work if step[0] == "browser_navigate"]
        blind = bool(navigations) and all(step[2] for step in navigations)
        landed = any(
            not error and not (blind and tool in ("browser_snapshot", "browser_wait"))
            for tool, _, error in work
        )
        if not work or landed:
            self.assertIsNone(outcome)
        else:
            self.assertEqual(outcome.display, "unsuccessful")
            self.assertTrue(
                all(
                    step[2]
                    for step in work
                    if step[0] != "browser_snapshot" and step[0] != "browser_wait"
                )
            )


WEEK = 7 * 86400


class ExpiringStore(MemoryStore):
    def __init__(self, clock: Clock) -> None:
        super().__init__()
        self.clock = clock
        self.used: dict[str, float] = {}

    def lapse(self) -> None:
        for key, used in list(self.used.items()):
            if self.clock() - used >= WEEK:
                self.data.pop(key, None)
                self.used.pop(key, None)

    async def get(self, key: str) -> dict | None:
        self.lapse()
        if key in self.data:
            self.used[key] = self.clock()
        return await super().get(key)

    async def put(self, key: str, value: dict) -> None:
        self.lapse()
        self.used[key] = self.clock()
        await super().put(key, value)

    async def put_new(self, key: str, value: dict) -> bool:
        self.lapse()
        if key in self.data:
            return False
        await self.put(key, value)
        return True

    async def items(self, prefix: str) -> list[tuple[str, dict]]:
        self.lapse()
        return await super().items(prefix)


async def idle(agent, progress):
    await asyncio.Event().wait()


async def keep_for_a_month(restarts: set[int], touching: bool) -> set[str]:
    clock = Clock()
    store = ExpiringStore(clock)
    first = Ledger(store, boot="b0", clock=clock)
    weekly = await first.schedule(
        title="Weekly",
        request="r",
        read_only=True,
        at=clock.now + 20 * 86400,
        every_seconds=WEEK,
    )
    later = await first.schedule(
        title="Later", request="r", read_only=True, at=clock.now + 25 * 86400
    )
    waiting = await first.accept(title="Unheard", request="r", read_only=False)
    await first.finish(waiting.id, Outcome(kind="finished", summary="Done."))
    keys = {f"job/{weekly.id}", f"job/{later.id}", f"task/{waiting.id}"}
    service = None
    with patch(
        "slate.tasks.service.TOUCH_SECONDS", 6 * 3600 if touching else float("inf")
    ):
        for hour in range(30 * 24):
            if service is None or hour in restarts:
                service = Tasks(
                    Ledger(store, boot=f"b{hour}", clock=clock),
                    lambda: ScriptedAgent(idle),
                    clock=clock,
                )
            await service.tick()
            clock.now += 3600
    store.lapse()
    return keys - set(store.data)


class KeepAliveTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_expiry_model_would_lose_records_without_touches(self):
        lost = await keep_for_a_month(set(), touching=False)
        self.assertTrue(lost)

    @settings(max_examples=40, deadline=None)
    @given(
        restarts=st.sets(st.integers(min_value=1, max_value=30 * 24 - 1), max_size=40)
    )
    def test_jobs_and_unheard_results_never_go_a_week_untouched(self, restarts):
        self.assertEqual(run(keep_for_a_month(restarts, touching=True)), set())

    async def test_touches_run_at_start_and_on_schedule_with_no_device(self):
        clock = Clock()
        store = ExpiringStore(clock)
        ledger = Ledger(store, boot="b1", clock=clock)
        job = await ledger.schedule(
            title="Far", request="r", read_only=True, at=clock.now + 30 * 86400
        )
        key = f"job/{job.id}"
        clock.now += 3600
        tasks = Tasks(ledger, lambda: ScriptedAgent(idle), clock=clock)
        with (
            patch("slate.tasks.service.HEARTBEAT_SECONDS", 0.01),
            patch("slate.tasks.service.TOUCH_SECONDS", 1800),
        ):
            await tasks.start()
            self.assertIsNone(tasks.connection)
            self.assertEqual(store.used[key], clock.now)
            for _ in range(3):
                clock.now += 3600
                touched = clock.now
                for _ in range(100):
                    await asyncio.sleep(0.01)
                    if store.used[key] == touched:
                        break
                self.assertEqual(store.used[key], touched)
            await tasks.close()


class TaskServiceTests(unittest.IsolatedAsyncioTestCase):
    def service(self, script, clock=None, store=None, boot=None):
        clock = clock or Clock()
        agents = []

        def factory():
            agent = ScriptedAgent(script)
            agents.append(agent)
            return agent

        ledger = Ledger(store or MemoryStore(), boot=boot, clock=clock)
        return Tasks(ledger, factory, clock=clock), agents

    async def test_acceptance_is_spoken_only_after_the_record_exists(self):
        release = asyncio.Event()

        async def script(agent, progress):
            await release.wait()
            return "The answer is 42."

        tasks, _ = self.service(script)
        seen_in_ledger = []

        async def notice(kind, detail):
            stored = await tasks.ledger.task(detail["task"].id)
            seen_in_ledger.append((kind, stored is not None, detail["text"]))

        trace = RunTrace()
        tasks.open_scope("s", Scope(kind="turn", trace=trace, notice=notice))
        task = await tasks.accept("s", "Find the answer", "find it", True)
        self.assertEqual(
            seen_in_ledger,
            [("accepted", True, speech.acceptance(task))],
        )
        self.assertEqual(trace.accepted, [task.id])
        release.set()
        await settle(tasks)
        final = await tasks.ledger.task(task.id)
        self.assertEqual(
            (final.state, final.outcome.summary), ("finished", "The answer is 42.")
        )

    async def test_result_is_spoken_once_and_only_after_a_played_receipt(self):
        tasks, _ = self.service(answer("It is sunny."))
        token, _ = turn_scope(tasks)
        task = await tasks.accept(token, "Weather", "check weather", True)
        await settle(tasks)
        first = Listener(["unconfirmed", "unconfirmed"])
        tasks.connect(first)
        await tasks.deliver_all()
        await tasks.deliver_all()
        self.assertEqual(
            [(item.delivery_id, item.replay) for item in first.heard],
            [(task.delivery_id + "-1", False)],
        )
        self.assertIsNone((await tasks.ledger.task(task.id)).spoken_at)
        tasks.disconnect(first)
        second = Listener(["played"])
        tasks.connect(second)
        await tasks.deliver_all()
        stored = await tasks.ledger.task(task.id)
        self.assertIsNotNone(stored.spoken_at)
        self.assertEqual(second.heard[0].text, speech.result(stored))
        self.assertEqual(
            (second.heard[0].delivery_id, second.heard[0].replay),
            (task.delivery_id + "-2", True),
        )
        third = Listener()
        tasks.connect(third)
        await tasks.deliver_all()
        self.assertEqual(third.heard, [])

    async def test_late_played_receipt_still_marks_spoken(self):
        tasks, _ = self.service(answer("Done here."))
        token, _ = turn_scope(tasks)
        task = await tasks.accept(token, "Late", "r", True)
        await settle(tasks)
        await tasks.played(task.delivery_id + "-3")
        self.assertIsNotNone((await tasks.ledger.task(task.id)).spoken_at)
        await tasks.played("dt-unknown")

    async def test_busy_device_keeps_the_result_for_later(self):
        tasks, _ = self.service(answer("Ok."))
        token, _ = turn_scope(tasks)
        task = await tasks.accept(token, "Busy", "r", True)
        await settle(tasks)
        listener = Listener(["busy", "busy", "busy", "played"])
        tasks.connect(listener)
        for _ in range(4):
            await tasks.deliver_all()
        self.assertEqual(len(listener.heard), 4)
        self.assertIsNotNone((await tasks.ledger.task(task.id)).spoken_at)

    async def test_the_device_hears_every_change_in_running_tasks(self):
        release = asyncio.Event()

        async def script(agent, progress):
            await release.wait()
            return "Done."

        tasks, _ = self.service(script)
        listener = Listener()
        tasks.connect(listener)
        token, _ = turn_scope(tasks)
        await tasks.accept(token, "First", "one", True)
        await tasks.accept(token, "Second", "two", True)
        self.assertEqual(listener.counts, [0, 1, 2])
        release.set()
        await settle(tasks)
        self.assertEqual(listener.counts, [0, 1, 2, 1, 0])
        late = Listener()
        late.closed = True
        tasks.connect(late)
        self.assertEqual(late.counts, [])

    async def test_forced_failure_is_spoken_as_failure(self):
        async def script(agent, progress):
            raise RuntimeError("Hermes run failed: the site is down")

        tasks, _ = self.service(script)
        token, _ = turn_scope(tasks)
        with self.assertLogs("slate.tasks", "ERROR"):
            task = await tasks.accept(token, "Fetch the page", "r", True)
            await settle(tasks)
        stored = await tasks.ledger.task(task.id)
        self.assertEqual(
            (stored.state, stored.outcome.display), ("failed", "unsuccessful")
        )
        said = speech.result(stored)
        self.assertTrue(said.startswith("Background task failed: Fetch the page."))

    async def test_claimed_action_without_evidence_is_unverified(self):
        async def script(agent, progress):
            await progress(
                {
                    "type": "approval.request",
                    "run_id": agent.run_id,
                    "request_id": "ask",
                }
            )
            while "ask" in tasks.live:
                await asyncio.sleep(0.01)
            await progress(
                {"type": "tool.completed", "tool": "send_message", "preview": "queued"}
            )
            entry = next(each for each in tasks.scopes.values() if each.kind == "task")
            entry.trace.claim("finished", "Sent to Sam.", "delivered to Sam")
            return "I sent it."

        tasks, agents = self.service(script)
        token, _ = turn_scope(tasks)
        task = await tasks.accept(token, "Email Sam", "r", False)
        while "ask" not in tasks.live:
            await asyncio.sleep(0.01)
        await tasks.decide("ask", agents[0].run_id, "once", "device")
        await settle(tasks)
        stored = await tasks.ledger.task(task.id)
        self.assertEqual(stored.state, "unverified")
        self.assertIn("not confirmed", speech.result(stored))

    async def test_read_only_task_refuses_every_approval(self):
        async def script(agent, progress):
            await progress(
                {
                    "type": "approval.request",
                    "run_id": agent.run_id,
                    "request_id": "buy",
                }
            )
            return "I could not buy it, read-only."

        tasks, agents = self.service(script)
        token, _ = turn_scope(tasks)
        await tasks.accept(token, "Look", "r", True)
        await settle(tasks)
        self.assertEqual(agents[0].approvals, [(agents[0].run_id, "buy", "deny")])
        self.assertEqual((await tasks.ledger.approval("buy")).decided_by, "read_only")

    async def test_an_answer_after_the_task_ended_is_moot_and_never_acts(self):
        clock = Clock()

        async def script(agent, progress):
            await progress(
                {
                    "type": "approval.request",
                    "run_id": agent.run_id,
                    "request_id": "pay",
                    "command": "Pay the electric bill",
                }
            )
            clock.now += 3 * 86400
            return "I could not pay it."

        tasks, agents = self.service(script, clock=clock)
        token, _ = turn_scope(tasks)
        task = await tasks.accept(token, "Pay bill", "r", False)
        await settle(tasks)
        self.assertEqual((await tasks.ledger.approval("pay")).state, "cancelled")
        with (
            self.assertLogs("slate.tasks", "WARNING"),
            self.assertRaises(MootError),
        ):
            await tasks.decide("pay", agents[0].run_id, "once", "device")
        self.assertEqual(agents[0].approvals, [])
        (moot,) = await tasks.ledger.moots()
        self.assertEqual(
            (moot.request_id, moot.choice, moot.by, moot.state, moot.task_id),
            ("pay", "once", "device", "cancelled", task.id),
        )
        listener = Listener()
        tasks.connect(listener)
        await tasks.deliver_all()
        notes = [item for item in listener.heard if item.delivery_id == moot.id]
        self.assertEqual(len(notes), 1)
        self.assertIn("no longer applies", notes[0].text)
        await tasks.deliver_all()
        self.assertEqual(
            len([item for item in listener.heard if item.delivery_id == moot.id]), 1
        )

    async def test_a_pending_approval_never_expires_on_its_own(self):
        clock = Clock()
        release = asyncio.Event()

        async def script(agent, progress):
            await progress(
                {"type": "approval.request", "run_id": agent.run_id, "request_id": "w"}
            )
            await release.wait()
            return "Sent."

        tasks, agents = self.service(script, clock=clock)
        token, _ = turn_scope(tasks)
        await tasks.accept(token, "Wait", "r", False)
        while "w" not in tasks.live:
            await asyncio.sleep(0.01)
        clock.now += 5 * 86400
        await tasks.tick()
        self.assertEqual((await tasks.ledger.approval("w")).state, "pending")
        approval = await tasks.decide("w", agents[0].run_id, "once", "device")
        self.assertEqual(approval.state, "approved")
        release.set()
        await settle(tasks)

    async def test_background_approval_question_is_delivered_while_pending(self):
        async def script(agent, progress):
            await progress(
                {
                    "type": "approval.request",
                    "run_id": agent.run_id,
                    "request_id": "q",
                    "command": "Send a text to Mom",
                }
            )
            while "q" in tasks.live:
                await asyncio.sleep(0.01)
            return "Not sent."

        tasks, agents = self.service(script)
        token, _ = turn_scope(tasks)
        await tasks.accept(token, "Text Mom", "r", False)
        while "q" not in tasks.live:
            await asyncio.sleep(0.01)
        listener = Listener()
        tasks.connect(listener)
        await tasks.deliver_all()
        self.assertEqual(listener.heard[0].delivery_id, "aq")
        self.assertTrue(listener.heard[0].text.startswith("Slate wants to "))
        self.assertTrue(listener.heard[0].text.endswith(" Yes or no?"))
        self.assertIn("Say yes or hold the button", listener.heard[0].screen)
        self.assertTrue(listener.heard[0].approval["voice"])
        self.assertNotIn("expires_in", listener.heard[0].approval)
        await tasks.decide("q", agents[0].run_id, "deny", "device")
        await settle(tasks)

    async def test_restart_reports_interrupted_and_reruns_read_only_once(self):
        store, clock = MemoryStore(), Clock()
        hold = asyncio.Event()

        async def blocked(agent, progress):
            await hold.wait()
            return "never"

        first, _ = self.service(blocked, clock=clock, store=store, boot="b1")
        await first.start()
        token, _ = turn_scope(first)
        action = await first.accept(token, "Send report", "r", False)
        lookup = await first.accept(token, "Look up", "r", True)
        await asyncio.sleep(0.05)
        await first.close()
        clock.now += 10
        early, _ = self.service(answer("x"), clock=clock, store=store, boot="b-early")
        await early.recover()
        self.assertEqual((await early.ledger.task(action.id)).state, "running")
        clock.now += 30
        second, agents = self.service(
            answer("Found it."), clock=clock, store=store, boot="b2"
        )
        listener = Listener()
        second.connect(listener)
        await second.start()
        await settle(second)
        await second.deliver_all()
        stored_action = await second.ledger.task(action.id)
        stored_lookup = await second.ledger.task(lookup.id)
        self.assertEqual(stored_action.state, "interrupted")
        self.assertEqual(stored_action.outcome.display, "interrupted")
        self.assertEqual((stored_lookup.state, stored_lookup.attempts), ("finished", 2))
        self.assertEqual(len(agents), 1)
        spoken = {item.task_id: item.text for item in listener.heard}
        self.assertIn("Background task interrupted: Send report.", spoken[action.id])
        self.assertIn("Found it.", spoken[lookup.id])
        await second.close()

    async def test_scheduled_job_fires_once_without_a_voice_request(self):
        clock = Clock()
        tasks, agents = self.service(answer("Reminder: stretch."), clock=clock)
        notices = []
        token, trace = turn_scope(tasks, notices)
        job = await tasks.schedule(
            token, "Stretch reminder", "remind me", True, clock.now + 90, None
        )
        self.assertEqual(trace.scheduled, [job.id])
        self.assertIn("in about 90 seconds", notices[0][1]["text"])
        tasks.close_scope(token)
        self.assertEqual(await tasks.fire(), [])
        clock.now += 90
        fired = await tasks.fire()
        self.assertEqual(len(fired), 1)
        self.assertEqual(await tasks.fire(), [])
        await settle(tasks)
        listener = Listener()
        tasks.connect(listener)
        await tasks.deliver_all()
        self.assertEqual(len(agents), 1)
        self.assertEqual(len(listener.heard), 1)
        self.assertTrue(listener.heard[0].text.startswith("Scheduled task done"))

    async def test_a_retried_start_is_the_same_task(self):
        tasks, agents = self.service(answer("Once."))
        token, trace = turn_scope(tasks)
        first = await tasks.accept(token, "Same", "same request", True)
        second = await tasks.accept(token, "Same", "same request", True)
        await settle(tasks)
        self.assertEqual(first.id, second.id)
        self.assertEqual(trace.accepted, [first.id])
        self.assertEqual(len(agents), 1)
        self.assertEqual(len(await tasks.ledger.tasks()), 1)

    async def test_completion_racing_the_approval_reply_still_counts(self):
        async def script(agent, progress):
            await progress(
                {"type": "approval.request", "run_id": agent.run_id, "request_id": "r"}
            )
            while "r" in tasks.live:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            entry = next(each for each in tasks.scopes.values() if each.kind == "task")
            entry.trace.claim("finished", "Sent.", RECEIPT)
            return "Sent."

        tasks, agents = self.service(script)
        token, _ = turn_scope(tasks)
        task = await tasks.accept(token, "Email Sam", "r", False)
        while "r" not in tasks.live:
            await asyncio.sleep(0.01)
        agent = agents[0]
        trace = next(
            each for each in tasks.scopes.values() if each.kind == "task"
        ).trace
        approve = agent.approve

        async def approve_then_tool_finishes_first(run_id, request_id, choice):
            await tasks.observe(
                {"type": "tool.completed", "tool": "send_message", "preview": RECEIPT},
                agent,
                trace,
                None,
                task.id,
            )
            await approve(run_id, request_id, choice)

        agent.approve = approve_then_tool_finishes_first
        await tasks.decide("r", agent.run_id, "once", "device")
        await settle(tasks)
        self.assertEqual((await tasks.ledger.task(task.id)).state, "finished")
        self.assertEqual((await tasks.ledger.approval("r")).state, "approved")

    async def test_an_approval_the_agent_refuses_is_not_left_approved(self):
        async def script(agent, progress):
            await progress(
                {"type": "approval.request", "run_id": agent.run_id, "request_id": "x"}
            )
            await asyncio.sleep(0.2)
            return "No."

        tasks, agents = self.service(script)
        token, _ = turn_scope(tasks)
        await tasks.accept(token, "Act", "r", False)
        while "x" not in tasks.live:
            await asyncio.sleep(0.01)

        async def refuse(*args):
            raise RuntimeError("approval_not_pending")

        agents[0].approve = refuse
        with (
            self.assertLogs("slate.tasks", "ERROR"),
            self.assertRaises(RuntimeError),
        ):
            await tasks.decide("x", agents[0].run_id, "once", "device")
        self.assertEqual((await tasks.ledger.approval("x")).state, "cancelled")
        await settle(tasks)

    async def test_a_hung_approval_call_never_leaves_a_request_deciding(self):
        async def script(agent, progress):
            await progress(
                {"type": "approval.request", "run_id": agent.run_id, "request_id": "h"}
            )
            await asyncio.sleep(0.3)
            return "No."

        tasks, agents = self.service(script)
        token, _ = turn_scope(tasks)
        await tasks.accept(token, "Act", "r", False)
        while "h" not in tasks.live:
            await asyncio.sleep(0.01)

        async def hang(*args):
            await asyncio.Event().wait()

        agents[0].approve = hang
        with (
            patch("slate.tasks.service.APPROVE_SECONDS", 0.05),
            self.assertLogs("slate.tasks", "ERROR"),
            self.assertRaises(TimeoutError),
        ):
            await tasks.decide("h", agents[0].run_id, "once", "device")
        self.assertEqual((await tasks.ledger.approval("h")).state, "cancelled")
        await settle(tasks)

    async def test_a_background_run_ending_clears_its_approval_on_the_device(self):
        async def script(agent, progress):
            await progress(
                {"type": "approval.request", "run_id": agent.run_id, "request_id": "e"}
            )
            return "Gave up."

        tasks, _ = self.service(script)
        listener = Listener()
        tasks.connect(listener)
        token, _ = turn_scope(tasks)
        await tasks.accept(token, "Act", "r", False)
        await settle(tasks)
        await tasks.deliver_all()
        self.assertEqual(listener.cleared, ["e"])
        self.assertEqual((await tasks.ledger.approval("e")).state, "cancelled")

    async def test_gives_up_loudly_after_many_unconfirmed_connections(self):
        tasks, _ = self.service(answer("Ok."))
        token, _ = turn_scope(tasks)
        task = await tasks.accept(token, "Quiet", "r", True)
        await settle(tasks)
        with self.assertLogs("slate.tasks", "ERROR") as logs:
            for _ in range(10):
                tasks.connect(Listener(["unconfirmed"]))
                await tasks.deliver_all()
        stored = await tasks.ledger.task(task.id)
        self.assertEqual(stored.unconfirmed, 8)
        self.assertIsNotNone(stored.given_up_at)
        self.assertIsNone(stored.spoken_at)
        self.assertIn("gave up speaking", logs.output[0])

    async def test_talking_over_a_result_never_makes_it_give_up(self):
        tasks, _ = self.service(answer("Ok."))
        token, _ = turn_scope(tasks)
        task = await tasks.accept(token, "Interrupted often", "r", True)
        await settle(tasks)
        for _ in range(12):
            tasks.connect(Listener(["cancelled"]))
            await tasks.deliver_all()
        stored = await tasks.ledger.task(task.id)
        self.assertEqual((stored.delivery_attempts, stored.unconfirmed), (12, 0))
        self.assertIsNone(stored.given_up_at)
        last = Listener()
        tasks.connect(last)
        await tasks.deliver_all()
        self.assertEqual(last.heard[0].delivery_id, task.delivery_id + "-13")
        self.assertIsNotNone((await tasks.ledger.task(task.id)).spoken_at)

    async def test_a_talked_over_result_waits_for_quiet_before_it_is_tried_again(self):
        tasks, _ = self.service(answer("Ok."))
        token, _ = turn_scope(tasks)
        task = await tasks.accept(token, "Talked over", "r", True)
        await settle(tasks)
        listener = Listener(["cancelled"])
        tasks.connect(listener)
        await tasks.deliver_all()
        for _ in range(140):
            listener.quiet = 1.0
            await tasks.deliver_all()
        self.assertEqual(len(listener.heard), 1)
        stored = await tasks.ledger.task(task.id)
        self.assertEqual(stored.delivery_attempts, 1)
        self.assertIsNone(stored.given_up_at)
        listener.quiet = service_module.QUIET_SECONDS
        await tasks.deliver_all()
        self.assertEqual(
            [item.delivery_id for item in listener.heard],
            [task.delivery_id + "-1", task.delivery_id + "-2"],
        )
        self.assertIsNotNone((await tasks.ledger.task(task.id)).spoken_at)

    async def test_retries_of_a_talked_over_result_back_off_with_quiet_windows(self):
        rng = random.Random(20261201)
        for _ in range(30):
            tasks, _ = self.service(answer("Ok."))
            token, _ = turn_scope(tasks)
            task = await tasks.accept(token, "Busy user", "r", True)
            await settle(tasks)
            gaps = [
                rng.choice([0.0, 2.0, 9.9, 10.0, 25.0, 50.0, 130.0]) for _ in range(30)
            ]
            listener = Listener(["cancelled"] * (len(gaps) + 1))
            tasks.connect(listener)
            await tasks.deliver_all()
            expected = 1
            for gap in gaps:
                listener.quiet = gap
                await tasks.deliver_all()
                needed = min(10.0 * 2 ** (expected - 1), 120.0)
                if gap >= needed:
                    expected += 1
                self.assertEqual(len(listener.heard), expected)
            stored = await tasks.ledger.task(task.id)
            self.assertEqual(stored.delivery_attempts, expected)
            self.assertIsNone(stored.given_up_at)

    async def test_a_result_talked_over_often_waits_at_most_two_minutes(self):
        tasks, _ = self.service(answer("Ok."))
        token, _ = turn_scope(tasks)
        await tasks.accept(token, "Often", "r", True)
        await settle(tasks)
        listener = Listener(["cancelled"] * 12)
        tasks.connect(listener)
        await tasks.deliver_all()
        for _ in range(11):
            listener.quiet = service_module.LONGEST_QUIET_SECONDS
            await tasks.deliver_all()
        self.assertEqual(len(listener.heard), 12)

    async def test_a_talked_over_approval_question_is_asked_again_after_quiet(self):
        tasks, _ = self.service(answer("Ok."))
        approval = Delivery(
            delivery_id="aq1",
            text="Slate needs your OK.",
            screen="OK needed",
            kind=None,
            approval={"run_id": "r", "request_id": "q1", "command": "c"},
        )
        listener = Listener(["cancelled"])
        listener.quiet = 0.0
        with patch.object(
            tasks, "pending_deliveries", AsyncMock(return_value=[approval])
        ):
            tasks.connect(listener)
            await tasks.deliver_all()
            await tasks.deliver_all()
            self.assertEqual(len(listener.heard), 1)
            listener.quiet = service_module.QUIET_SECONDS
            await tasks.deliver_all()
        self.assertEqual([item.delivery_id for item in listener.heard], ["aq1", "aq1"])

    async def test_a_talked_over_note_is_kept_until_it_plays(self):
        tasks, _ = self.service(answer("Ok."))
        note = Delivery(
            delivery_id="n1", text="Too late.", screen="Too late", kind=None
        )
        tasks.notes.append(note)
        listener = Listener(["cancelled"])
        listener.quiet = 0.0
        tasks.connect(listener)
        await tasks.deliver_all()
        self.assertIn(note, tasks.notes)
        listener.quiet = service_module.QUIET_SECONDS
        await tasks.deliver_all()
        self.assertNotIn(note, tasks.notes)
        self.assertEqual([item.delivery_id for item in listener.heard], ["n1", "n1"])

    async def test_a_result_the_user_keeps_dismissing_is_retired_after_eight(self):
        tasks, _ = self.service(answer("Ok."))
        token, _ = turn_scope(tasks)
        task = await tasks.accept(token, "Dismissed", "r", True)
        await settle(tasks)
        listener = Listener(["dismissed"] * 20)
        tasks.connect(listener)
        with self.assertLogs("slate.tasks", "ERROR") as logs:
            for _ in range(20):
                listener.quiet = service_module.LONGEST_QUIET_SECONDS
                await tasks.deliver_all()
        stored = await tasks.ledger.task(task.id)
        self.assertEqual(len(listener.heard), 8)
        self.assertIsNotNone(stored.given_up_at)
        self.assertIsNone(stored.spoken_at)
        self.assertIn("dismissed", logs.output[0])

    async def test_a_dismissed_note_is_dropped(self):
        tasks, _ = self.service(answer("Ok."))
        note = Delivery(
            delivery_id="n2", text="Too late.", screen="Too late", kind=None
        )
        tasks.notes.append(note)
        listener = Listener(["dismissed"])
        tasks.connect(listener)
        await tasks.deliver_all()
        self.assertNotIn(note, tasks.notes)

    async def test_a_talked_over_approval_is_said_in_a_live_call_at_once(self):
        tasks, _ = self.service(answer("Ok."))
        approval = Delivery(
            delivery_id="aq2",
            text="Slate needs your OK.",
            screen="OK needed",
            kind=None,
            approval={"run_id": "r", "request_id": "q2", "command": "c"},
        )
        listener = Listener(["cancelled", "said in call"])
        listener.quiet = 0.0
        with patch.object(
            tasks, "pending_deliveries", AsyncMock(return_value=[approval])
        ):
            tasks.connect(listener)
            await tasks.deliver_all()
            listener.call = object()
            await tasks.deliver_all()
        self.assertEqual([item.delivery_id for item in listener.heard], ["aq2", "aq2"])

    async def test_quiet_timers_stop_with_their_connection(self):
        tasks, _ = self.service(answer("Ok."))
        token, _ = turn_scope(tasks)
        await tasks.accept(token, "Timers", "r", True)
        await settle(tasks)
        first = Listener(["cancelled"])
        first.quiet = 0.0
        tasks.connect(first)
        await tasks.deliver_all()
        old = tasks.connection
        self.assertIsNotNone(old.waking)
        tasks.connect(Listener())
        self.assertIsNone(old.waking)
        tasks.wake_after(old, 0.01)
        self.assertIsNone(old.waking)
        current = tasks.connection
        tasks.wake_after(current, 5)
        self.assertIsNotNone(current.waking)
        tasks.disconnect(current.listener)
        self.assertIsNone(current.waking)

    async def test_a_talked_over_result_wakes_the_delivery_loop_once_quiet(self):
        with patch.object(service_module, "QUIET_SECONDS", 0.05):
            tasks, _ = self.service(answer("Ok."))
            token, _ = turn_scope(tasks)
            await tasks.accept(token, "Talked over", "r", True)
            await settle(tasks)
            tasks.connect(Listener(["cancelled"]))
            await tasks.deliver_all()
            tasks.wake.clear()
            await asyncio.wait_for(tasks.wake.wait(), 1)

    async def test_a_new_connection_tries_a_talked_over_result_right_away(self):
        tasks, _ = self.service(answer("Ok."))
        token, _ = turn_scope(tasks)
        task = await tasks.accept(token, "Reconnect", "r", True)
        await settle(tasks)
        first = Listener(["cancelled"])
        first.quiet = 0.0
        tasks.connect(first)
        await tasks.deliver_all()
        second = Listener()
        second.quiet = 0.5
        tasks.connect(second)
        await tasks.deliver_all()
        self.assertEqual(second.heard[0].delivery_id, task.delivery_id + "-2")

    async def test_an_occurrence_saved_but_never_started_starts_on_the_next_tick(self):
        clock = Clock()
        tasks, agents = self.service(answer("Tick."), clock=clock)
        token, _ = turn_scope(tasks)
        job = await tasks.schedule(token, "Tick", "r", True, clock.now + 5, 60)
        clock.now += 5
        fired = await tasks.ledger.fire_due()
        self.assertEqual(len(fired), 1)
        stored = await tasks.ledger.store.get(f"job/{job.id}")
        stored["next_at"] = fired[0].due_at
        stored["enabled"] = True
        await tasks.ledger.store.put(f"job/{job.id}", stored)
        again = await tasks.fire()
        self.assertEqual([each.id for each in again], [fired[0].id])
        await settle(tasks)
        self.assertEqual(len(agents), 1)

    async def test_a_crashed_worker_reruns_only_safe_work(self):
        tasks, agents = self.service(answer("Again."))
        acting = await tasks.ledger.accept(title="Act", request="r", read_only=False)
        reading = await tasks.ledger.accept(title="Read", request="r", read_only=True)
        waiting = await tasks.ledger.accept(title="Wait", request="r", read_only=False)
        await tasks.ledger.begin(acting.id)
        await tasks.ledger.begin(reading.id)
        with self.assertLogs("slate.tasks", "ERROR"):
            await tasks.recover()
        await settle(tasks)
        self.assertEqual((await tasks.ledger.task(acting.id)).state, "interrupted")
        self.assertEqual((await tasks.ledger.task(reading.id)).state, "finished")
        self.assertEqual((await tasks.ledger.task(waiting.id)).state, "unverified")
        self.assertEqual(len(agents), 2)

    async def test_lease_reads_skip_the_cache(self):
        clock = Clock()
        inner = MemoryStore()
        cached = CachedStore(inner, fresh_seconds=3600)
        mine = Ledger(cached, boot="mine", clock=clock)
        await mine.heartbeat()
        self.assertEqual(await mine.live_boots(), {"mine"})
        await inner.put("boot/other", {"seen": clock.now})
        self.assertEqual(await mine.live_boots(), {"mine", "other"})

    async def test_tasks_cannot_start_other_tasks_and_ended_scopes_are_refused(self):
        tasks, _ = self.service(answer("x"))
        tasks.open_scope("task-scope", Scope(kind="task", trace=RunTrace()))
        with self.assertRaisesRegex(LedgerError, "cannot start"):
            await tasks.accept("task-scope", "Nested", "r", True)
        with self.assertRaisesRegex(LedgerError, "ended"):
            await tasks.accept("gone", "Late", "r", True)
        with self.assertRaisesRegex(LedgerError, "ended"):
            tasks.report("gone", "finished", "s", "e")


CHICAGO = Place(
    city="Chicago",
    region="Illinois",
    country="United States",
    latitude=41.88,
    longitude=-87.63,
    time_zone="America/Chicago",
)


class Steps:
    def __init__(self) -> None:
        self.reached = asyncio.Queue()
        self.go = asyncio.Event()

    async def pause(self, name: str) -> None:
        self.go.clear()
        await self.reached.put(name)
        await self.go.wait()

    async def next(self) -> str:
        return await asyncio.wait_for(self.reached.get(), 2)

    def resume(self) -> None:
        self.go.set()


def status_app(tasks: Tasks) -> FastAPI:
    api = FastAPI()
    api.include_router(router, prefix="/api")
    api.state.tasks = tasks
    return api


def asgi(api: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api), base_url="http://slate.test"
    )


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


class StatusTests(unittest.IsolatedAsyncioTestCase):
    def service(self, script, clock=None):
        clock = clock or Clock()
        ledger = Ledger(MemoryStore(), clock=clock)
        return Tasks(ledger, lambda: ScriptedAgent(script), clock=clock), clock

    def open_turn(self, tasks: Tasks, place: Place | None = None) -> str:
        tasks.open_scope(
            "turn-scope",
            Scope(kind="turn", trace=RunTrace(), turn_id="t1", place=place),
        )
        return "turn-scope"

    async def test_live_step_follows_runtime_events_and_clears_when_it_ends(self):
        steps = Steps()

        async def script(agent, progress):
            await steps.pause("begun")
            await progress({"type": "tool.started", "tool": "delegate_task"})
            await progress({"type": "subagent.start", "goal": "a", "task_index": 0})
            await progress({"type": "subagent.start", "goal": "b", "task_index": 1})
            await progress({"type": "subagent.complete", "status": "completed"})
            await steps.pause("fanned out")
            await progress({"type": "subagent.complete", "status": "failed"})
            await progress({"type": "tool.completed", "tool": "delegate_task"})
            await steps.pause("between")
            await progress({"type": "tool.started", "tool": "web_search"})
            await steps.pause("searching")
            await progress({"type": "tool.completed", "tool": "web_search"})
            return "Two of three sites answered."

        tasks, clock = self.service(script)
        token = self.open_turn(tasks)
        task = await tasks.accept(token, "Check three sites", "check them", True)
        label = {
            "delegate_task": "Working on parts in parallel",
            "web_search": "Searching the web",
        }.get
        seen = []
        for expected in ("begun", "fanned out", "between", "searching"):
            self.assertEqual(await steps.next(), expected)
            clock.now += 10
            (running,) = (await tasks.status(token, label))["running"]
            seen.append(
                (
                    running["current_step"],
                    running["elapsed_seconds"],
                    running["tools_run"],
                    running.get("parallel_parts"),
                )
            )
            steps.resume()
        await settle(tasks)
        self.assertEqual(
            seen,
            [
                ("Getting started", 10, 0, None),
                (
                    "Working on parts in parallel",
                    20,
                    0,
                    {"started": 2, "finished": 1, "failed": 0},
                ),
                (
                    "Going over what it found",
                    30,
                    1,
                    {"started": 2, "finished": 2, "failed": 1},
                ),
                (
                    "Searching the web",
                    40,
                    1,
                    {"started": 2, "finished": 2, "failed": 1},
                ),
            ],
        )
        self.assertEqual(tasks.activity, {})
        status = await tasks.status(token, label)
        self.assertEqual(status["running"], [])
        self.assertEqual(
            [(each["task_id"], each["outcome"]) for each in status["recent"]],
            [(task.id, "finished")],
        )

    async def test_a_failed_run_clears_its_live_step(self):
        steps = Steps()

        async def script(agent, progress):
            await progress({"type": "tool.started", "tool": "web_search"})
            await steps.pause("searching")
            raise RuntimeError("Hermes run failed: the provider is down")

        tasks, _ = self.service(script)
        token = self.open_turn(tasks)
        task = await tasks.accept(token, "Look it up", "r", True)
        self.assertEqual(await steps.next(), "searching")
        self.assertEqual(set(tasks.activity), {task.id})
        with self.assertLogs("slate.tasks", "ERROR"):
            steps.resume()
            await settle(tasks)
        self.assertEqual(tasks.activity, {})
        (recent,) = (await tasks.status(token, str))["recent"]
        self.assertEqual((recent["outcome"], recent["told_user"]), ("failed", False))

    async def test_turn_events_never_count_as_task_progress(self):
        tasks, _ = self.service(answer("x"))
        await tasks.observe(
            {"type": "tool.started", "tool": "web_search"},
            ScriptedAgent(answer("x")),
            RunTrace(),
            None,
            None,
            "t1",
        )
        self.assertEqual(tasks.activity, {})

    async def test_status_route_needs_a_live_turn_scope(self):
        tasks, _ = self.service(answer("x"))
        tasks.open_scope("task-scope", Scope(kind="task", trace=RunTrace()))
        async with asgi(status_app(tasks)) as client:
            missing = await client.get("/api/tasks/status")
            self.assertEqual(missing.status_code, 401)
            for token in ("ended-scope", "task-scope"):
                refused = await client.get("/api/tasks/status", headers=bearer(token))
                self.assertEqual(refused.status_code, 409, token)
            token = self.open_turn(tasks)
            ok = await client.get("/api/tasks/status", headers=bearer(token))
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertEqual(
                (ok.json()["running"], ok.json()["scheduled"], ok.json()["recent"]),
                ([], [], []),
            )
            tasks.close_scope(token)
            late = await client.get("/api/tasks/status", headers=bearer(token))
            self.assertEqual(late.status_code, 409)

    async def test_status_route_reports_running_waiting_scheduled_and_recent(self):
        steps = Steps()

        async def script(agent, progress):
            if agent.messages[0].endswith("Book"):
                await progress({"type": "tool.started", "tool": "browser_click"})
                await progress(
                    {
                        "type": "approval.request",
                        "request_id": "req-1",
                        "run_id": agent.run_id,
                        "command": "<browser_click> (plugin approval rule)",
                        "description": 'Click "Book now" on example.com/rooms',
                    }
                )
                await steps.pause("asking")
                return "Not booked."
            if agent.messages[0].endswith("Compare"):
                await progress({"type": "tool.started", "tool": "web_search"})
                await steps.pause("comparing")
                return "Sony wins."
            if agent.messages[0].endswith("Broken"):
                raise RuntimeError("Hermes run failed: provider down")
            return "Done."

        tasks, clock = self.service(script)
        token = self.open_turn(tasks, CHICAGO)
        for number in range(6):
            await tasks.accept(token, f"Old {number}", f"old {number}", True)
            await settle(tasks)
            clock.now += 60
        with self.assertLogs("slate.tasks", "ERROR"):
            await tasks.accept(token, "Broken lookup", "Broken", True)
            await settle(tasks)
        clock.now += 30
        compare = await tasks.accept(token, "Compare headphones", "Compare", True)
        self.assertEqual(await steps.next(), "comparing")
        book = await tasks.accept(token, "Book a room", "Book", False)
        self.assertEqual(await steps.next(), "asking")
        job = await tasks.schedule(
            token, "Morning weather", "weather", True, clock.now + 3 * 3600, 86400
        )
        clock.now += 45
        async with asgi(status_app(tasks)) as client:
            response = await client.get("/api/tasks/status", headers=bearer(token))
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        running = {each["title"]: each for each in body["running"]}
        self.assertEqual(set(running), {"Compare headphones", "Book a room"})
        self.assertEqual(
            {
                key: running["Compare headphones"][key]
                for key in ("task_id", "state", "elapsed_seconds", "current_step")
            },
            {
                "task_id": compare.id,
                "state": "running",
                "elapsed_seconds": 45,
                "current_step": "Searching the web",
            },
        )
        self.assertIsNone(running["Compare headphones"]["waiting_for_approval"])
        self.assertEqual(running["Book a room"]["task_id"], book.id)
        self.assertEqual(
            running["Book a room"]["waiting_for_approval"],
            'Click "Book now" on example.com/rooms',
        )
        self.assertEqual(
            running["Book a room"]["current_step"], step_label("browser_click")
        )
        self.assertEqual(
            body["scheduled"],
            [
                {
                    "job_id": job.id,
                    "title": "Morning weather",
                    "next_run": when_text(job.next_at, clock.now, "America/Chicago"),
                    "repeats_every_seconds": 86400,
                }
            ],
        )
        self.assertIn("today", body["scheduled"][0]["next_run"])
        self.assertEqual(
            [(each["title"], each["outcome"]) for each in body["recent"]],
            [
                ("Broken lookup", "failed"),
                ("Old 5", "finished"),
                ("Old 4", "finished"),
                ("Old 3", "finished"),
                ("Old 2", "finished"),
            ],
        )
        self.assertEqual(body["recent"][0]["ended_seconds_ago"], 75)
        self.assertEqual(body["recent"][1]["summary"], "Done.")
        self.assertIn("not done yet", body["note"])
        steps.resume()
        await settle(tasks)

    async def test_list_tasks_tool_reads_the_status_route_end_to_end(self):
        steps = Steps()

        async def script(agent, progress):
            await progress({"type": "tool.started", "tool": "web_extract"})
            await steps.pause("reading")
            return "Python.org is up."

        tasks, clock = self.service(script)
        token = self.open_turn(tasks)
        await tasks.accept(token, "Check python.org", "check", True)
        self.assertEqual(await steps.next(), "reading")
        clock.now += 12
        api = status_app(tasks)
        real = httpx.AsyncClient

        def routed(**options):
            return real(transport=httpx.ASGITransport(app=api), **options)

        with (
            patch.dict(os.environ, {"SLATE_PUBLIC_URL": "https://slate.test"}),
            patch("slate.agent.device_mcp.httpx.AsyncClient", routed),
        ):
            server = build_server(mode="monty")
            tools = {tool.name: tool for tool in await server.list_tools()}
            result = await server.call_tool("list_tasks", {"scope": token})
            refused = await server.call_tool("list_tasks", {"scope": "ended"})
        self.assertEqual(set(tools["list_tasks"].input_schema["properties"]), {"scope"})
        (running,) = result.structured_content["running"]
        self.assertEqual(
            (running["title"], running["current_step"], running["elapsed_seconds"]),
            ("Check python.org", step_label("web_extract"), 12),
        )
        self.assertEqual(refused.structured_content["status"], 409)
        steps.resume()
        await settle(tasks)


if __name__ == "__main__":
    unittest.main()
