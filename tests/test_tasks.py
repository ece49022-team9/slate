import asyncio
import unittest

from hypothesis import given, settings
from hypothesis import strategies as st
from slate.tasks import speech
from slate.tasks.judge import RunTrace, judge
from slate.tasks.ledger import APPROVAL_SECONDS, RERUNS, Ledger, LedgerError
from slate.tasks.records import TERMINAL, Outcome
from slate.tasks.service import Delivery, Scope, Tasks
from slate.tasks.store import MemoryStore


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
        self.answers = list(answers or [])

    async def deliver(self, item: Delivery) -> str:
        self.heard.append(item)
        return self.answers.pop(0) if self.answers else "played"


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

    @settings(max_examples=150, deadline=None)
    @given(
        waits=st.lists(st.floats(min_value=0, max_value=200), max_size=6),
        choice=st.sampled_from(["once", "deny", "always", "session", "yes", ""]),
    )
    def test_approvals_need_an_exact_choice_before_they_expire(self, waits, choice):
        async def scenario():
            clock = Clock()
            ledger = Ledger(MemoryStore(), clock=clock)
            approval = await ledger.open_approval(
                request_id="ask", run_id="run", command="send email"
            )
            decided = None
            for wait in waits:
                clock.now += wait
                if decided is None:
                    try:
                        decided = await ledger.decide("ask", "run", choice, "device")
                    except LedgerError:
                        pass
                with self.assertRaises(LedgerError):
                    await ledger.decide("ask", "other-run", "once", "device")
            final = await ledger.approval("ask")
            if decided is not None:
                self.assertIn(choice, ("once", "deny"))
                self.assertLess(decided.decided_at, approval.expires_at)
                self.assertEqual(
                    final.state, "approved" if choice == "once" else "denied"
                )
            elif clock.now >= approval.expires_at:
                await ledger.expire_due()
                self.assertEqual((await ledger.approval("ask")).state, "expired")
            else:
                self.assertEqual(final.state, "pending")

        run(scenario())


completions = st.lists(
    st.tuples(
        st.sampled_from(
            ["send_message", "web_search", "mcp_slate_device_report_outcome"]
        ),
        st.sampled_from(["", "message id 42 sent", "sunny and 70", "error"]),
        st.booleans(),
    ),
    max_size=6,
)


class JudgeProperties(unittest.TestCase):
    @settings(max_examples=300, deadline=None)
    @given(
        before=completions,
        after=completions,
        decision=st.sampled_from([None, "approved", "denied", "expired"]),
        claim=st.one_of(
            st.none(),
            st.tuples(
                st.sampled_from(["finished", "failed"]),
                st.sampled_from(["message id 42 sent", "sunny and 70", "made up"]),
            ),
        ),
        read_only=st.booleans(),
    )
    def test_success_needs_evidence_from_after_the_action(
        self, before, after, decision, claim, read_only
    ):
        trace = RunTrace(read_only=read_only)
        for tool, preview, error in before:
            trace.tool_completed(tool, preview, error)
        if decision is not None:
            trace.approval_opened("ask", "send email")
            trace.approval_closed("ask", decision)
        action_index = len(trace.completions)
        for tool, preview, error in after:
            trace.tool_completed(tool, preview, error)
        if claim is not None:
            trace.claim(claim[0], "summary", claim[1])
        outcome = judge(trace, status="completed", answer="An answer.")
        if outcome is not None and outcome.kind == "finished":
            self.assertIsNotNone(claim)
            self.assertEqual(claim[0], "finished")
            since = action_index if decision == "approved" else 0
            matched = [
                each
                for each in trace.completions[since:]
                if not each.error
                and "report_outcome" not in each.tool
                and claim[1] in each.preview
            ]
            self.assertTrue(matched)
            if decision == "approved":
                action = trace.completions[trace.decisions[0].completion]
                self.assertFalse(action.error)
        if decision == "approved" and outcome is None:
            self.fail("An action without a verdict must never fall back to prose")
        if decision in ("denied", "expired") and not read_only:
            if claim is None or claim[0] == "finished":
                self.assertEqual(outcome.kind, "failed")
                self.assertEqual(outcome.display, "unable_to_continue")
        if outcome is not None:
            self.assertIn(outcome.kind, ("finished", "failed", "unverified"))

    def test_a_failed_run_is_a_failure_whatever_the_prose_says(self):
        trace = RunTrace()
        trace.claim("finished", "Sent it", "message id 42 sent")
        outcome = judge(trace, status="failed", answer="I sent it.", error="boom")
        self.assertEqual(outcome.kind, "failed")

    def test_unverified_is_spoken_as_failure(self):
        outcome = Outcome(kind="unverified", reason="no_evidence")
        said = speech.turn_result(outcome)
        self.assertIn("treat it as not done", said)
        self.assertEqual(outcome.display, "unsuccessful")

    def test_read_only_answer_without_actions_is_left_to_the_prose(self):
        self.assertIsNone(
            judge(RunTrace(read_only=True), status="completed", answer="Hi.")
        )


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
        self.assertEqual(
            [(item.delivery_id, item.replay) for item in first.heard],
            [(task.delivery_id + "-1", False), (task.delivery_id + "-2", True)],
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
            (task.delivery_id + "-3", True),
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

    async def test_approval_expires_after_two_minutes_and_the_task_cannot_continue(
        self,
    ):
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
            while "pay" in tasks.live:
                await asyncio.sleep(0.01)
            return "I paid the bill."

        tasks, agents = self.service(script, clock=clock)
        token, _ = turn_scope(tasks)
        task = await tasks.accept(token, "Pay bill", "r", False)
        while "pay" not in tasks.live:
            await asyncio.sleep(0.01)
        clock.now += APPROVAL_SECONDS - 1
        self.assertEqual(await tasks.expire(), [])
        clock.now += 1
        expired = await tasks.expire()
        self.assertEqual([each.request_id for each in expired], ["pay"])
        await settle(tasks)
        self.assertEqual(agents[0].approvals, [(agents[0].run_id, "pay", "deny")])
        stored = await tasks.ledger.task(task.id)
        self.assertEqual(stored.outcome.reason, "approval_expired")
        self.assertEqual(stored.outcome.display, "unable_to_continue")
        self.assertIn("expired after two minutes", speech.result(stored))
        with self.assertRaises(LedgerError):
            await tasks.decide("pay", agents[0].run_id, "once", "device")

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
        self.assertIn("Approve it on Slate", listener.heard[0].text)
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

    async def test_tasks_cannot_start_other_tasks_and_ended_scopes_are_refused(self):
        tasks, _ = self.service(answer("x"))
        tasks.open_scope("task-scope", Scope(kind="task", trace=RunTrace()))
        with self.assertRaisesRegex(LedgerError, "cannot start"):
            await tasks.accept("task-scope", "Nested", "r", True)
        with self.assertRaisesRegex(LedgerError, "ended"):
            await tasks.accept("gone", "Late", "r", True)
        with self.assertRaisesRegex(LedgerError, "ended"):
            tasks.report("gone", "finished", "s", "e")


if __name__ == "__main__":
    unittest.main()
