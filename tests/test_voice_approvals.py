import asyncio
import json
import signal
import unittest
from unittest.mock import AsyncMock, Mock, patch

import uvicorn
from hypothesis import given, settings
from hypothesis import strategies as st
from slate import serving, stopping
from slate.tasks import answers, speech
from slate.tasks.judge import RunTrace
from slate.tasks.ledger import Ledger
from slate.tasks.records import Approval, TurnRecord
from slate.tasks.service import Tasks
from slate.tasks.store import MemoryStore
from slate.voice.audio import SAMPLE_RATE
from slate.voice.session import RESTARTING, Hello, VoiceSession
from slate.voice.turn import Turn

SEND = 'Click "Send" on mail.example.com/compose, which may send a message'
CLICK = 'Click "1d 1d" on finance.yahoo.com/quote/ANT/chart/'
PAY = 'Click "Pay now" on shop.example.com/checkout, which may spend money'


def setUpModule():
    backends = patch("slate.voice.session.speech_backends", return_value={})
    backends.start()
    unittest.addModuleCleanup(backends.stop)


class Clock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def sure(label: str, p: float = 0.99):
    async def classify(question: str, words: str) -> dict[str, float]:
        rest = (1 - p) / 2
        found = {"yes": rest, "no": rest, "other": rest}
        found[label] = p
        return found

    return classify


async def never(question: str, words: str) -> dict[str, float]:
    raise AssertionError("the classifier must not be asked")


class WaitsForOK:
    def __init__(self, command: str = SEND, request_id: str = "ask-1") -> None:
        self.command = command
        self.request_id = request_id
        self.run_id = None
        self.choice = None
        self.decided = asyncio.Event()
        self.closed = False
        self.timings = {}
        self.last_run = {}

    async def run(self, message, progress=None, *, device_context=None, place=None):
        self.run_id = "run-1"
        await progress({"type": "tool.started", "tool": "browser_click"})
        await progress(
            {
                "type": "approval.request",
                "run_id": "run-1",
                "request_id": self.request_id,
                "command": self.command,
            }
        )
        await self.decided.wait()
        if self.choice == "deny":
            return "I did not send it."
        await progress(
            {"type": "tool.completed", "tool": "browser_click", "preview": "Sent"}
        )
        return "Sent."

    async def approve(self, run_id, request_id, choice):
        self.choice = choice
        self.decided.set()

    async def close(self):
        self.closed = True


class Slow:
    def __init__(self) -> None:
        self.run_id = None
        self.release = asyncio.Event()
        self.closed = False
        self.timings = {}
        self.last_run = {}

    async def run(self, message, progress=None, *, device_context=None, place=None):
        self.run_id = "run-slow"
        await progress({"type": "message.interim", "text": "Let me look."})
        await progress({"type": "tool.started", "tool": "web_search"})
        await self.release.wait()
        return "It is sunny."

    async def approve(self, run_id, request_id, choice):
        pass

    async def close(self):
        self.closed = True


def fresh(**_):
    return Mock(close=AsyncMock(), timings={}, last_run={})


async def until(check, seconds: float = 3.0) -> None:
    async with asyncio.timeout(seconds):
        while not check():
            await asyncio.sleep(0.005)


class JudgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_exact_yes_phrases_approve_without_the_classifier(self):
        for words in [
            "Yes.",
            "yes please",
            "Okay, yes.",
            "Go ahead",
            "do it",
            "Confirm.",
            "Approve",
            "yeah",
        ]:
            verdict = await answers.judge("q", words, classifier=never)
            self.assertEqual((verdict.choice, verdict.judged_by), ("once", "phrase"))

    async def test_exact_no_phrases_decline_without_the_classifier(self):
        for words in ["No.", "no thanks", "Cancel", "stop", "Deny.", "don't"]:
            verdict = await answers.judge("q", words, classifier=never)
            self.assertEqual((verdict.choice, verdict.judged_by), ("deny", "phrase"))

    async def test_a_sure_classifier_answers_casual_words(self):
        verdict = await answers.judge(
            "q", "yeah sure send it", classifier=sure("yes", 0.97)
        )
        self.assertEqual((verdict.choice, verdict.judged_by), ("once", "model"))
        self.assertAlmostEqual(verdict.confidence, 0.97)
        verdict = await answers.judge("q", "nah leave it", classifier=sure("no", 0.95))
        self.assertEqual(verdict.choice, "deny")

    async def test_ambiguous_words_answer_nothing(self):
        for label, p in [("other", 0.99), ("yes", 0.85), ("no", 0.6)]:
            verdict = await answers.judge(
                "q", "hmm maybe later", classifier=sure(label, p)
            )
            self.assertIsNone(verdict.choice)
        verdict = await answers.judge("q", "yes no", classifier=sure("other"))
        self.assertIsNone(verdict.choice)

    async def test_a_tv_saying_yes_in_the_background_answers_nothing(self):
        said = "and the answer is yes folks stay tuned after the break"
        verdict = await answers.judge("q", said, classifier=sure("other", 0.98))
        self.assertIsNone(verdict.choice)
        verdict = await answers.judge("q", said, model=False, classifier=never)
        self.assertIsNone(verdict.choice)

    async def test_a_classifier_failure_is_unclear_never_a_yes(self):
        async def broken(question, words):
            raise RuntimeError("down")

        verdict = await answers.judge("q", "sure thing", classifier=broken)
        self.assertIsNone(verdict.choice)

    @settings(max_examples=300, deadline=None)
    @given(
        st.lists(
            st.sampled_from(
                ["yes", "no", "the", "answer", "is", "maybe", "send", "it", "folks"]
            ),
            min_size=2,
            max_size=8,
        ),
        st.floats(min_value=0, max_value=answers.SURE - 1e-6),
    )
    def test_nothing_short_of_an_exact_phrase_or_a_sure_model_answers(self, words, p):
        said = " ".join(words)

        async def unsure(question, words):
            return {"yes": p, "no": p, "other": 1 - p}

        verdict = asyncio.run(answers.judge("q", said, classifier=unsure))
        if answers.plain(said) in answers.YES:
            self.assertEqual(verdict.choice, "once")
        elif answers.plain(said) in answers.NO:
            self.assertEqual(verdict.choice, "deny")
        else:
            self.assertIsNone(verdict.choice)


class TemplateTests(unittest.TestCase):
    def ask(self, command: str) -> str:
        return speech.approval_question(
            Approval(request_id="r", run_id="x", command=command, created_at=0)
        )

    def test_the_question_names_the_action_the_site_and_the_stakes(self):
        self.assertEqual(
            self.ask(SEND),
            "Slate wants to click Send on mail.example.com. This sends it as you. "
            "Yes or no?",
        )
        self.assertEqual(
            self.ask(
                'Click "Place your order" on www.amazon.com/gp/buy, which may spend '
                "money"
            ),
            "Slate wants to click Place your order on amazon.com. This may spend "
            "your money. Yes or no?",
        )
        self.assertEqual(
            self.ask("Send a message to Shreya"),
            "Slate wants to send a message to Shreya. This sends it as you. Yes or no?",
        )
        self.assertEqual(
            self.ask("Enter a payment card number"),
            "Slate wants to enter your payment card number. This may spend your "
            "money. Yes or no?",
        )

    def test_the_screen_says_to_say_yes_or_hold_the_button(self):
        screen = speech.approval_screen(
            Approval(request_id="r", run_id="x", command=SEND, created_at=0)
        )
        self.assertTrue(screen.endswith("Say yes or hold the button."))


class VoiceApprovalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stopping.reset()
        self.clock = Clock()
        self.store = MemoryStore()
        self.tasks = Tasks(
            Ledger(self.store, boot="old", clock=self.clock),
            lambda: Slow(),
            clock=self.clock,
        )
        socket = Mock(send_text=AsyncMock(), send_bytes=AsyncMock(), close=AsyncMock())
        self.spoken: list[str] = []
        self.classify = never
        self.patches = [
            patch("slate.voice.session.create_agent", fresh),
            patch("slate.voice.session.speak_stream", self.speak),
            patch("slate.voice.session.HANDOFF_SECONDS", 30.0),
            patch("slate.tasks.answers.classify", self.classifier),
        ]
        for each in self.patches:
            each.start()
        self.session = VoiceSession(
            socket, Hello(type="hello", rate=SAMPLE_RATE), self.tasks
        )
        self.tasks.connect(self.session)

    async def classifier(self, question, words):
        return await self.classify(question, words)

    async def speak(self, text, *, timings):
        self.spoken.append(text)
        yield b"\x01\x00" * 160

    async def asyncTearDown(self):
        await self.session.close()
        await self.tasks.close()
        for each in self.patches:
            each.stop()
        stopping.reset()

    def frames(self):
        return [
            json.loads(call.args[0])
            for call in self.session.socket.send_text.await_args_list
        ]

    def frames_of(self, turn_id):
        return [frame for frame in self.frames() if frame.get("turn_id") == turn_id]

    async def heard(self, turn_id: str, words: str, origin: str | None = None):
        async def transcribe(audio, *, timings, pauses=False, flush_seconds=None):
            yield words

        turn = Turn(id=turn_id, origin=origin)
        turn.finish()
        self.session.turn = turn
        with patch("slate.voice.session.transcribe_stream", transcribe):
            await asyncio.wait_for(self.session.transcribe(turn), 5)
        return self.frames_of(turn_id)

    async def park(self, agent=None):
        agent = agent or WaitsForOK()
        self.session.agent = agent
        frames = await self.heard("t1", "Tell Sam I'm running late")
        return agent, frames

    async def test_an_approval_in_a_turn_parks_its_run_and_asks_the_template(self):
        agent, frames = await self.park()
        kinds = [frame["type"] for frame in frames]
        approval = next(frame for frame in frames if frame["type"] == "approval")
        self.assertTrue(approval["voice"])
        self.assertEqual(approval["request_id"], "ask-1")
        final = [f for f in frames if f["type"] == "reply" and f.get("final")][-1]
        self.assertEqual(final["answer_for"], "ask-1")
        self.assertEqual(final["delivery_id"], "aask-1")
        self.assertNotIn("expects_reply", final)
        self.assertNotIn("outcome", kinds)
        self.assertIn("Say yes or hold the button.", final["text"])
        self.assertIn(
            "Slate wants to click Send on mail.example.com. This sends it as you. "
            "Yes or no?",
            " ".join(self.spoken),
        )
        tasks = await self.tasks.ledger.tasks()
        self.assertEqual([task.state for task in tasks], ["running"])
        self.assertEqual(
            (await self.tasks.ledger.approval("ask-1")).task_id, tasks[0].id
        )
        self.assertIsNone(agent.choice)

    async def test_a_clear_spoken_yes_approves_and_is_kept_as_evidence(self):
        agent, _ = await self.park()
        self.session.played("aask-1")
        await until(lambda: self.tasks.asked is not None)
        frames = await self.heard("t2", "Yes, please.", origin="approval")
        self.assertEqual(agent.choice, "once")
        self.assertIn(
            {"type": "approval_cleared", "request_id": "ask-1"}, self.frames()
        )
        self.assertEqual(self.spoken[-1], speech.APPROVED)
        self.assertIn("completed", [f.get("kind") for f in frames])
        evidence = await self.tasks.ledger.answer("ask-1")
        self.assertEqual(
            (evidence.via, evidence.choice, evidence.judged_by, evidence.words),
            ("voice", "once", "phrase", "Yes, please."),
        )
        self.assertEqual((await self.tasks.ledger.approval("ask-1")).state, "approved")

    async def test_a_clear_spoken_no_declines(self):
        agent, _ = await self.park()
        self.session.played("aask-1")
        await until(lambda: self.tasks.asked is not None)
        await self.heard("t2", "No.", origin="approval")
        self.assertEqual(agent.choice, "deny")
        self.assertEqual(self.spoken[-1], speech.DECLINED)

    async def test_a_classifier_yes_approves_only_when_sure(self):
        agent, _ = await self.park()
        self.session.played("aask-1")
        await until(lambda: self.tasks.asked is not None)
        self.classify = sure("yes", 0.97)
        await self.heard("t2", "yeah sure send it", origin="approval")
        self.assertEqual(agent.choice, "once")
        evidence = await self.tasks.ledger.answer("ask-1")
        self.assertEqual(evidence.judged_by, "model")
        self.assertAlmostEqual(evidence.confidence, 0.97)

    async def test_talking_over_the_question_withdraws_it_and_it_is_asked_again(self):
        agent, _ = await self.park()
        frames = await self.heard("t2", "Yes.", origin="approval")
        self.assertIsNone(agent.choice)
        final = [f for f in frames if f["type"] == "reply" and f.get("final")][-1]
        self.assertEqual(final["answer_for"], "ask-1")
        self.assertNotEqual(final["delivery_id"], "aask-1")
        self.assertTrue(any(f["type"] == "approval" for f in frames))
        self.assertEqual((await self.tasks.ledger.approval("ask-1")).state, "pending")

    async def test_unclear_words_ask_once_more_then_leave_it_to_the_button(self):
        agent, _ = await self.park()
        self.session.played("aask-1")
        await until(lambda: self.tasks.asked is not None)
        self.classify = sure("other")
        first = await self.heard("t2", "hmm what was that", origin="approval")
        final = [f for f in first if f["type"] == "reply" and f.get("final")][-1]
        self.assertEqual(final["answer_for"], "ask-1")
        self.assertIn(speech.ASK_AGAIN, " ".join(self.spoken))
        second = await self.heard("t3", "I don't know", origin="approval")
        final = [f for f in second if f["type"] == "reply" and f.get("final")][-1]
        self.assertNotIn("answer_for", final)
        self.assertTrue(" ".join(self.spoken).endswith(speech.LEFT_ON_SCREEN))
        self.assertIsNone(agent.choice)
        self.assertEqual((await self.tasks.ledger.approval("ask-1")).state, "pending")

    async def test_a_tv_saying_yes_during_the_window_approves_nothing(self):
        agent, _ = await self.park()
        self.session.played("aask-1")
        await until(lambda: self.tasks.asked is not None)
        self.classify = sure("other", 0.98)
        await self.heard(
            "t2", "and the answer is yes folks stay tuned", origin="approval"
        )
        self.assertIsNone(agent.choice)

    async def test_a_request_that_just_changed_needs_a_fresh_answer(self):
        first = WaitsForOK(request_id="ask-0")
        await self.park(first)
        self.session.played("aask-0")
        await until(lambda: self.tasks.asked is not None)
        self.tasks.live.pop("ask-0", None)
        await self.tasks.cancel_approval("ask-0", "run ended")
        self.clock.now += 10
        second = WaitsForOK(command=CLICK, request_id="ask-2")
        self.session.agent = second
        await self.heard("t5", "Check the one day chart")
        self.session.played("aask-2")
        await until(
            lambda: (
                self.tasks.asked is not None and self.tasks.asked.request_id == "ask-2"
            )
        )
        self.assertTrue(self.tasks.asked.changed)
        await self.heard("t6", "Yes.", origin="approval")
        self.assertIsNone(second.choice)
        self.assertIn(speech.JUST_CHANGED, " ".join(self.spoken))
        await self.heard("t7", "Yes.", origin="approval")
        self.assertEqual(second.choice, "once")

    async def test_a_request_unchanged_for_30_seconds_takes_the_first_yes(self):
        first = WaitsForOK(request_id="ask-0")
        await self.park(first)
        self.session.played("aask-0")
        await until(lambda: self.tasks.asked is not None)
        self.tasks.live.pop("ask-0", None)
        await self.tasks.cancel_approval("ask-0", "run ended")
        self.clock.now += 31
        second = WaitsForOK(command=CLICK, request_id="ask-2")
        self.session.agent = second
        await self.heard("t5", "Check the one day chart")
        self.session.played("aask-2")
        await until(
            lambda: (
                self.tasks.asked is not None and self.tasks.asked.request_id == "ask-2"
            )
        )
        await self.heard("t6", "Yes.", origin="approval")
        self.assertEqual(second.choice, "once")

    async def wake_turn(self, turn_id: str, words: str):
        async def transcribe(audio, *, timings, pauses=False, flush_seconds=None):
            yield words

        with patch("slate.voice.session.transcribe_stream", transcribe):
            await self.session.start_turn(turn_id, "wake")
            self.session.turn.finish()
            await asyncio.wait_for(self.session.turn_task, 5)
        return [
            f
            for f in self.frames_of(turn_id)
            if f["type"] == "reply" and f.get("final")
        ][-1]

    async def test_a_yes_in_the_next_held_or_wake_turn_answers_the_question(self):
        agent, _ = await self.park()
        self.session.played("aask-1")
        await until(lambda: self.tasks.asked is not None)
        await self.wake_turn("t4", "Yes.")
        self.assertEqual(agent.choice, "once")
        self.assertEqual((await self.tasks.ledger.answer("ask-1")).via, "voice")

    async def test_a_yes_long_after_the_question_asks_it_again(self):
        agent, _ = await self.park()
        self.session.played("aask-1")
        await until(lambda: self.tasks.asked is not None)
        self.clock.now += 31
        final = await self.wake_turn("t4", "Yes.")
        self.assertIsNone(agent.choice)
        self.assertEqual(final["answer_for"], "ask-1")

    async def test_a_yes_after_another_turn_took_the_screen_asks_again(self):
        agent, _ = await self.park()
        self.session.played("aask-1")
        await until(lambda: self.tasks.asked is not None)
        self.tasks.asked.turns = 1
        final = await self.wake_turn("t4", "Yes.")
        self.assertIsNone(agent.choice)
        self.assertEqual(final["answer_for"], "ask-1")

    async def test_a_wake_turn_with_other_words_goes_to_the_agent(self):
        agent, _ = await self.park()
        self.session.played("aask-1")
        await until(lambda: self.tasks.asked is not None)
        turn = Turn(id="t9", origin="wake")
        verdict = await self.session.answer_by_voice(turn, "what time is it", [])
        self.assertIsNone(verdict)
        self.assertIsNone(self.tasks.asked)
        waiting = await self.tasks.pending_deliveries()
        self.assertEqual(
            [item.approval["request_id"] for item in waiting if item.approval],
            ["ask-1"],
        )

    async def test_the_web_owner_page_answers_a_parked_approval(self):
        agent, _ = await self.park()
        self.session.played("aask-1")
        await until(lambda: self.tasks.asked is not None)
        await self.tasks.decide("ask-1", "run-1", "once", "web")
        self.assertEqual(agent.choice, "once")
        self.assertIn(
            {"type": "approval_cleared", "request_id": "ask-1"}, self.frames()
        )
        self.assertIsNone(self.tasks.asked)
        self.assertEqual((await self.tasks.ledger.answer("ask-1")).via, "web")
        verdict = await self.session.answer_by_voice(
            Turn(id="t9", origin="approval"), "Yes.", []
        )
        self.assertEqual(verdict, ("Nothing is waiting for your OK right now.", None))

    async def test_a_spoken_answer_clears_the_card_once(self):
        agent, _ = await self.park()
        self.session.played("aask-1")
        await until(lambda: self.tasks.asked is not None)
        await self.heard("t2", "Yes.", origin="approval")
        cleared = [f for f in self.frames() if f["type"] == "approval_cleared"]
        self.assertEqual(cleared, [{"type": "approval_cleared", "request_id": "ask-1"}])

    async def test_the_button_still_answers_and_is_kept_as_evidence(self):
        agent, _ = await self.park()
        await self.session.control(
            {
                "type": "approve",
                "run_id": "run-1",
                "request_id": "ask-1",
                "choice": "once",
            }
        )
        self.assertEqual(agent.choice, "once")
        evidence = await self.tasks.ledger.answer("ask-1")
        self.assertEqual((evidence.via, evidence.words), ("button", ""))

    async def test_a_reoffered_question_gets_a_fresh_delivery_id(self):
        await self.park()
        self.session.played("aask-1")
        await until(lambda: self.tasks.asked is not None)
        turn = Turn(id="t9", origin="wake")
        self.assertIsNone(
            await self.session.answer_by_voice(turn, "what time is it", [])
        )
        first = [i for i in await self.tasks.pending_deliveries() if i.approval]
        self.assertEqual(first[0].delivery_id, "aask-1-r1")
        self.assertEqual(first[0].key, "aask-1")
        self.tasks.connection.tries.pop("aask-1", None)
        self.tasks.offers["ask-1"] += 1
        second = [i for i in await self.tasks.pending_deliveries() if i.approval]
        self.assertEqual(second[0].delivery_id, "aask-1-r2")

    async def test_one_approval_at_a_time_on_the_card(self):
        await self.park()
        self.session.played("aask-1")
        await until(lambda: self.tasks.asked is not None)
        other = WaitsForOK(request_id="ask-5")
        self.session.agent = other
        turn = Turn(id="t8")
        self.session.turn = turn
        await asyncio.wait_for(self.session.respond(turn, "Also email Pat", []), 5)
        self.assertIn(
            "I'll ask right after the request already on the screen",
            " ".join(self.spoken),
        )
        waiting = await self.tasks.pending_deliveries()
        self.assertEqual(
            [item.approval["request_id"] for item in waiting if item.approval],
            ["ask-1"],
        )

    async def test_the_stop_notice_fits_the_device_outcome_rules(self):
        self.session.turn = Turn(id="t1")
        await self.session.stopping_notice()
        frame = self.frames()[-1]
        self.assertEqual(frame["type"], "outcome")
        self.assertEqual(frame["kind"], "interrupted")
        for field, limit in (("label", 24), ("title", 40), ("detail", 96)):
            self.assertLessEqual(len(frame[field]), limit)
            self.assertTrue(all(" " <= c <= "~" for c in frame[field]))
        self.assertEqual(frame, {"type": "outcome", "turn_id": "t1", **RESTARTING})


class RestartTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stopping.reset()
        self.clock = Clock()
        self.store = MemoryStore()
        self.spoken: list[str] = []
        self.patches = [
            patch("slate.voice.session.create_agent", fresh),
            patch("slate.voice.session.speak_stream", self.speak),
            patch("slate.voice.session.HANDOFF_SECONDS", 30.0),
        ]
        for each in self.patches:
            each.start()

    async def asyncTearDown(self):
        for each in self.patches:
            each.stop()
        stopping.reset()

    async def speak(self, text, *, timings):
        self.spoken.append(text)
        yield b"\x01\x00" * 160

    def session(self, tasks):
        socket = Mock(send_text=AsyncMock(), send_bytes=AsyncMock(), close=AsyncMock())
        session = VoiceSession(socket, Hello(type="hello", rate=SAMPLE_RATE), tasks)
        tasks.connect(session)
        return session

    def tasks(self, boot):
        return Tasks(
            Ledger(self.store, boot=boot, clock=self.clock),
            lambda: Slow(),
            clock=self.clock,
        )

    async def turn(self, session, agent, text):
        async def transcribe(audio, *, timings, pauses=False, flush_seconds=None):
            yield text

        session.agent = agent
        turn = Turn(id="t1")
        turn.finish()
        session.turn = turn
        session.turn_task = asyncio.ensure_future(self.drive(session, turn, transcribe))
        return turn

    async def drive(self, session, turn, transcribe):
        with patch("slate.voice.session.transcribe_stream", transcribe):
            await session.transcribe(turn)

    async def restart(self):
        self.clock.now += 60
        after = self.tasks("new")
        await after.recover()
        heard = []

        class Ear:
            closed = False

            async def deliver(self, item):
                heard.append(item)
                return "played"

            async def clear(self, request_id):
                return True

            def background(self, running):
                pass

        after.connect(Ear())
        await after.deliver_all()
        return after, heard

    async def test_a_restart_while_an_approval_waits_says_nothing_was_done(self):
        before = self.tasks("old")
        await before.ledger.heartbeat()
        session = self.session(before)
        agent = WaitsForOK(command=CLICK)
        await self.turn(session, agent, "Show me the one day chart for ANT")
        await asyncio.wait_for(session.turn_task, 5)
        stopping.begin()
        await session.stopping_notice()
        await session.close()
        await before.close()
        self.assertEqual((await before.ledger.approval("ask-1")).state, "pending")
        after, heard = await self.restart()
        self.assertEqual(len(heard), 1)
        item = heard[0]
        self.assertEqual(item.kind, "interrupted")
        self.assertEqual(
            item.text,
            "Your request was interrupted: Show me the one day chart for ANT. Slate "
            "restarted while it waited for your OK to click 1d on finance.yahoo.com, "
            "so nothing was done. Ask me again if you still want it.",
        )
        self.assertEqual((await after.ledger.approval("ask-1")).state, "cancelled")
        self.assertIsNone(agent.choice)
        await after.close()

    async def test_a_restart_mid_turn_reports_the_turn_through_the_ledger(self):
        before = self.tasks("old")
        await before.ledger.heartbeat()
        session = self.session(before)
        agent = Slow()
        await self.turn(session, agent, "What is the weather in Lafayette")
        await until(lambda: agent.run_id is not None)
        await asyncio.sleep(0.05)
        stopping.begin()
        await session.close()
        await before.close()
        records = await before.ledger.turns()
        self.assertEqual([record.state for record in records], ["running"])
        after, heard = await self.restart()
        self.assertEqual(
            [item.text for item in heard],
            [
                "Your request was interrupted: What is the weather in Lafayette. "
                "Slate restarted before it finished. Ask me again if you still "
                "want it."
            ],
        )
        self.assertEqual([item.kind for item in heard], ["interrupted"])
        self.assertEqual(
            [record.state for record in await after.ledger.turns()], ["reported"]
        )
        await after.close()

    async def test_a_turn_that_finished_is_never_reported_after_a_restart(self):
        before = self.tasks("old")
        await before.ledger.heartbeat()
        session = self.session(before)
        agent = Slow()
        agent.release.set()
        await self.turn(session, agent, "What is the weather")
        await asyncio.wait_for(session.turn_task, 5)
        stopping.begin()
        await session.close()
        await before.close()
        after, heard = await self.restart()
        self.assertEqual(heard, [])
        self.assertEqual(
            [record.state for record in await after.ledger.turns()], ["answered"]
        )
        await after.close()

    async def test_a_lost_device_keeps_the_run_going_and_hears_the_result_later(self):
        tasks = self.tasks("only")
        session = self.session(tasks)
        agent = Slow()
        await self.turn(session, agent, "What is the weather in Lafayette")
        await until(lambda: agent.run_id is not None)
        await asyncio.sleep(0.05)
        await session.close()
        self.assertFalse(agent.closed)
        agent.release.set()
        await until(lambda: tasks.running == {})
        finished = await tasks.ledger.tasks()
        self.assertEqual([task.state for task in finished], ["finished"])
        self.assertIn("It is sunny.", speech.result(finished[0]))
        self.assertEqual(
            [record.state for record in await tasks.ledger.turns()], ["handed_off"]
        )
        await tasks.close()

    async def test_old_readers_ignore_the_new_ledger_keys(self):
        ledger = Ledger(self.store, boot="b", clock=self.clock)
        await ledger.open_turn(
            TurnRecord(id="r1", title="t", request="r", boot="", started_at=1)
        )
        await ledger.open_approval(request_id="a", run_id="x", command="c")
        self.assertEqual(await ledger.tasks(), [])
        self.assertEqual(len(await ledger.approvals()), 1)
        self.assertEqual(await ledger.moots(), [])


class ReviewFixTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stopping.reset()
        self.clock = Clock()
        self.store = MemoryStore()

    async def asyncTearDown(self):
        stopping.reset()

    def tasks(self, boot):
        return Tasks(
            Ledger(self.store, boot=boot, clock=self.clock),
            lambda: Slow(),
            clock=self.clock,
        )

    async def test_a_restart_mid_answer_never_says_nothing_was_paid(self):
        before = self.tasks("old")
        await before.ledger.heartbeat()
        task = await before.ledger.accept(
            title="Pay the bill", request="Pay the bill", read_only=False
        )
        await before.ledger.begin(task.id)
        await before.ledger.open_approval(
            request_id="pay",
            run_id="run",
            command=PAY,
            task_id=task.id,
        )
        await before.ledger.claim_decision("pay", "run", "once", "device")
        self.clock.now += 60
        after = self.tasks("new")
        await after.recover()
        halted = await after.ledger.task(task.id)
        self.assertEqual(halted.state, "interrupted")
        self.assertNotIn("nothing was", halted.outcome.summary)
        self.assertEqual(
            (await after.ledger.approval("pay")).decided_by, "restart mid-answer"
        )

    async def test_a_restart_while_pending_still_says_nothing_was_paid(self):
        before = self.tasks("old")
        await before.ledger.heartbeat()
        task = await before.ledger.accept(
            title="Pay the bill", request="Pay the bill", read_only=False
        )
        await before.ledger.begin(task.id)
        await before.ledger.open_approval(
            request_id="pay",
            run_id="run",
            command=PAY,
            task_id=task.id,
        )
        self.clock.now += 60
        after = self.tasks("new")
        await after.recover()
        halted = await after.ledger.task(task.id)
        self.assertIn("nothing was sent or paid", halted.outcome.summary)

    async def test_asking_the_same_request_again_resets_its_turn_count(self):
        tasks = self.tasks("b")
        asked = tasks.put_to_user("r1")
        asked.turns = 2
        self.assertFalse(tasks.fresh(asked))
        again = tasks.put_to_user("r1")
        self.assertIs(again, asked)
        self.assertTrue(tasks.fresh(again))

    async def test_an_offered_question_holds_the_card_until_it_is_heard(self):
        tasks = self.tasks("b")
        for request_id in ("r1", "r2"):
            await tasks.ledger.open_approval(
                request_id=request_id, run_id="x", command="Send a message to Pat"
            )
            await tasks.ledger.attach_approval(request_id, "t" + request_id)
            tasks.live[request_id] = Mock()
            self.clock.now += 1
        tasks.offered("r2")
        waiting = await tasks.pending_deliveries()
        self.assertEqual(
            [item.approval["request_id"] for item in waiting if item.approval],
            ["r2"],
        )
        tasks.forget_ask("r2", True)
        waiting = await tasks.pending_deliveries()
        self.assertEqual(
            [item.approval["request_id"] for item in waiting if item.approval],
            ["r1"],
        )

    async def test_a_run_that_ends_while_the_server_stops_is_reported_not_failed(
        self,
    ):
        before = self.tasks("old")
        await before.ledger.heartbeat()
        run = asyncio.get_running_loop().create_future()
        agent = Mock(close=AsyncMock())
        task = await before.adopt(
            request="Book a table",
            turn_id="t1",
            scope="s1",
            trace=RunTrace(),
            agent=agent,
            run=run,
        )
        stopping.begin()
        run.set_exception(RuntimeError("gateway shut down"))
        await until(lambda: not before.running)
        self.assertEqual((await before.ledger.task(task.id)).state, "running")
        stopping.reset()
        self.clock.now += 60
        after = self.tasks("new")
        await after.recover()
        self.assertEqual((await after.ledger.task(task.id)).state, "interrupted")


class StopSignalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stopping.reset()

    async def asyncTearDown(self):
        stopping.reset()

    async def test_the_first_signal_tells_devices_before_uvicorn_exits(self):
        order = []

        async def hook():
            order.append("hook")
            await asyncio.sleep(0.05)
            order.append("hook done")

        stopping.on_stop(hook)
        server = serving.Server(uvicorn.Config(app=None))
        server.loop = asyncio.get_running_loop()
        server.handle_exit(signal.SIGTERM, None)
        self.assertTrue(stopping.active())
        self.assertFalse(server.should_exit)
        await until(lambda: server.should_exit)
        self.assertEqual(order, ["hook", "hook done"])

    async def test_a_second_signal_exits_at_once(self):
        async def hook():
            await asyncio.sleep(10)

        stopping.on_stop(hook)
        server = serving.Server(uvicorn.Config(app=None))
        server.loop = asyncio.get_running_loop()
        server.handle_exit(signal.SIGINT, None)
        server.handle_exit(signal.SIGTERM, None)
        self.assertTrue(server.should_exit)

    async def test_a_stuck_hook_is_cut_off(self):
        async def hook():
            await asyncio.sleep(10)

        stopping.on_stop(hook)
        with self.assertLogs("slate.stopping", level="ERROR"):
            await stopping.stop(0.05)


class DisconnectCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_keep_warm_stops_when_a_cancelled_ping_turns_into_an_error(self):
        from slate.voice.client import keep_warm

        started = asyncio.Event()

        async def ping():
            started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                raise RuntimeError("the client turned the cancel into this") from None

        backend = Mock()
        backend.warm.remote.aio = ping
        task = asyncio.create_task(keep_warm("stt", backend, lambda: True))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)

    async def test_a_session_finishes_closing_when_its_serving_task_is_cancelled(self):
        closing = asyncio.Event()
        release = asyncio.Event()
        agent = Mock()

        async def slow_close():
            closing.set()
            await release.wait()

        agent.close = slow_close
        socket = Mock(
            send_text=AsyncMock(),
            send_bytes=AsyncMock(),
            close=AsyncMock(),
            receive=AsyncMock(return_value={"type": "websocket.disconnect"}),
        )
        with (
            patch("slate.voice.session.create_agent", return_value=agent),
            patch("slate.voice.session.speech_backends", return_value={}),
        ):
            session = VoiceSession(
                socket, Hello(type="hello", rate=SAMPLE_RATE), Tasks.in_memory(fresh)
            )
        serving = asyncio.create_task(session.serve())
        await asyncio.wait_for(closing.wait(), 2)
        serving.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await serving
        self.assertFalse(session.close_done.is_set())
        release.set()
        await asyncio.wait_for(session.close_done.wait(), 2)
