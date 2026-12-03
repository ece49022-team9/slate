import asyncio
import base64
import json
import re
import time
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from slate.home import CLOCK, Place, situation
from slate.time_zone import default_zone
from slate.voice.live import (
    APPROVED,
    BACK_ON_THE_LINE,
    BACKEND_CONTEXT,
    FAILED,
    INSTRUCTIONS,
    MOVED,
    ON_THE_LINE,
    UNSAID,
    WITHDRAWN,
    LiveCall,
    Words,
    ok_question,
    outcome,
)
from test_voice_session import AUTH, FakeAgent, cloud

QUESTION = "What is seven plus five?"
RATE = 16_000
FILLER = b"\x00\x10" * (RATE // 25)


def setUpModule():
    backends = patch("slate.voice.session.speech_backends", return_value={})
    backends.start()
    unittest.addModuleCleanup(backends.stop)


def event(kind: str, **fields) -> SimpleNamespace:
    return SimpleNamespace(type=kind, **fields)


def words(kind: str, start_ms: int, text: str) -> SimpleNamespace:
    return event(
        f"session.{kind}_transcript.delta",
        start_ms=start_ms,
        end_ms=start_ms + 200,
        delta=text,
    )


def handoff(delegation_id: str, offset_ms: int) -> SimpleNamespace:
    return event(
        "session.delegation.created",
        offset_ms=offset_ms,
        delegation=SimpleNamespace(id=delegation_id, target="client"),
    )


def closed(reason: str = "close_requested", seconds: float = 4.0) -> SimpleNamespace:
    return event(
        "session.closed", reason=reason, usage=SimpleNamespace(seconds=seconds)
    )


class FakeLive:
    def __init__(
        self, script: list | None = None, ask_after: int = 0, voiced: bool = True
    ) -> None:
        self.events: asyncio.Queue = asyncio.Queue()
        for item in script or []:
            self.events.put_nowait(item)
        self.ask_after = ask_after
        self.voiced = voiced
        self.asked = False
        self.heard = bytearray()
        self.starts: list[dict] = []
        self.created: list[dict] = []
        self.commentary: list[dict] = []
        self.thinking: list[dict] = []
        self.session = SimpleNamespace(
            start=self.start,
            close=self.close,
            input_audio=SimpleNamespace(append=self.append),
            commentary=SimpleNamespace(append=self.comment),
            thinking=SimpleNamespace(append=self.think),
        )

    def client(self) -> SimpleNamespace:
        @asynccontextmanager
        async def connect(**options):
            yield self

        async def create(*, session: dict, transport: dict):
            self.created.append({"session": session, "transport": transport})
            return SimpleNamespace(
                session=SimpleNamespace(id="sess_rtc"),
                transport=SimpleNamespace(sdp="answer-sdp", type="webrtc"),
            )

        return SimpleNamespace(
            live=SimpleNamespace(
                connect=connect,
                create=create,
                sideband=SimpleNamespace(connect=connect),
            )
        )

    async def start(self, *, session: dict) -> None:
        self.starts.append(session)
        self.events.put_nowait(
            event("session.started", session=SimpleNamespace(id="sess"))
        )

    async def append(self, *, audio: str) -> None:
        self.heard += base64.b64decode(audio)
        if self.ask_after and len(self.heard) >= self.ask_after and not self.asked:
            self.asked = True
            self.events.put_nowait(
                event("session.output_audio.delta", delta=base64.b64encode(FILLER))
            )
            self.events.put_nowait(words("input", 0, QUESTION))
            self.events.put_nowait(handoff("only", 1000))

    async def comment(self, *, content: str, delegation_id: str | None):
        self.commentary.append({"delegation_id": delegation_id, "content": content})
        self.events.put_nowait(words("output", 2000, " " + content))
        if self.voiced:
            speech = event("session.output_audio.delta", delta=base64.b64encode(FILLER))
            asyncio.get_running_loop().call_later(0.35, self.events.put_nowait, speech)

    async def think(self, *, content: str, delegation_id: str | None):
        self.thinking.append({"delegation_id": delegation_id, "content": content})

    async def close(self) -> None:
        self.events.put_nowait(closed())

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.events.get()


START = datetime(2026, 12, 1, 22, 43, 10, tzinfo=UTC)
LAFAYETTE = Place(
    city="West Lafayette",
    region="Indiana",
    country="United States",
    latitude=40.4259,
    longitude=-86.9081,
    time_zone="America/Indiana/Indianapolis",
)


def section(text: str, start: str, end: str) -> str:
    return text[text.index(start) : text.index(end, text.index(start))]


class LivePolicyTests(unittest.TestCase):
    def test_simple_timeless_answers_stay_with_the_voice_model(self):
        kept = section(
            INSTRUCTIONS, "Do not delegate to the backend when:", "When you answer"
        )
        for gone in (
            "answers facts, numbers, and math",
            "wants a fact, a number, or some math",
        ):
            self.assertNotIn(gone, INSTRUCTIONS)
        for answered in (
            "simple math",
            "unit conversion",
            "what a word means",
            "general fact that doesn't change",
            "current local time, the date, or the day of the week",
        ):
            self.assertIn(answered, kept)
        self.assertIn("Currency rates change, so delegate those.", kept)
        self.assertIn("answer right away in one short sentence", INSTRUCTIONS)
        self.assertIn('with no "Checking." first', INSTRUCTIONS)
        self.assertIn('"one hundred twenty" for 120', INSTRUCTIONS)

    def test_live_information_memory_the_screen_and_actions_still_go_to_the_agent(
        self,
    ):
        handed = section(
            INSTRUCTIONS, "Delegate to the backend when:", "Do not delegate"
        )
        for needed in (
            "the weather",
            "news",
            "sports scores",
            "stock prices",
            "look up on the web",
            "asks you to remember something",
            "their own facts, preferences, or past conversations",
            "on Slate's screen, or the orb changed",
            "send a message",
            "a reminder, a timer, or a schedule",
            "use the browser",
            "anything in their accounts or tools",
            "corrects a request that is still being worked on",
            "answers a question that an update asked",
        ):
            self.assertIn(needed, handed)
        tool = section(INSTRUCTIONS, "Backend tools:", "Delegate to the backend")
        self.assertNotIn("math", tool)
        self.assertIn("as soon as they finish", INSTRUCTIONS)
        self.assertIn("Don't guess the answer while you wait.", INSTRUCTIONS)


class LiveCallTests(unittest.IsolatedAsyncioTestCase):
    def call(self, live: FakeLive, delegate, approve=None) -> LiveCall:
        call = LiveCall(
            delegate=delegate,
            approve=approve or AsyncMock(),
            speak=Mock(),
            send=AsyncMock(),
            client=live.client(),
        )
        call.connection = live
        return call

    async def test_a_new_home_reaches_a_running_call_and_its_reconnects(self):
        live = FakeLive()
        call = LiveCall(
            delegate=AsyncMock(),
            approve=AsyncMock(),
            speak=Mock(),
            send=AsyncMock(),
            client=live.client(),
            situation="Today is Tuesday at this Slate's home, Chicago.",
        )
        self.assertTrue(call.config()["instructions"].startswith(INSTRUCTIONS.rstrip()))
        self.assertIn("Chicago", call.config()["instructions"])
        self.assertIn("Chicago", call.media()["instructions"])
        call.resituate("Today is Tuesday at this Slate's home, Phoenix.")
        self.assertEqual(live.thinking, [])
        call.connection = live
        call.resituate("Today is Tuesday at this Slate's home, Denver.")
        await self.settle(call)
        self.assertEqual(
            live.thinking,
            [
                {
                    "delegation_id": None,
                    "content": MOVED
                    + "\nToday is Tuesday at this Slate's home, Denver.",
                }
            ],
        )
        self.assertIn("Denver", call.config()["instructions"])
        self.assertNotIn("Chicago", call.config()["instructions"])
        plain = LiveCall(
            delegate=AsyncMock(), approve=AsyncMock(), speak=Mock(), send=AsyncMock()
        )
        self.assertEqual(plain.config()["instructions"], INSTRUCTIONS)

    def clocked(self, live: FakeLive) -> list[str]:
        return [
            note["content"]
            for note in live.thinking
            if note["content"].startswith(CLOCK)
        ]

    async def heard(self, live: FakeLive, call: LiveCall, text: str) -> None:
        live.events.put_nowait(words("input", 0, text))
        async with asyncio.timeout(5):
            while not live.events.empty():
                await asyncio.sleep(0.01)
        await self.settle(call)

    async def test_a_call_starts_with_the_local_time_and_date_in_its_instructions(
        self,
    ):
        for place, home in ((LAFAYETTE, "West Lafayette, Indiana"), (None, None)):
            live = FakeLive()
            call = LiveCall(
                delegate=AsyncMock(),
                approve=AsyncMock(),
                speak=Mock(),
                send=AsyncMock(),
                client=live.client(),
                situation=situation(place, START, "live"),
                zone="America/Indiana/Indianapolis",
                now=lambda: START,
            )
            for instructions in (
                call.config()["instructions"],
                call.media()["instructions"],
            ):
                self.assertTrue(instructions.startswith(INSTRUCTIONS.rstrip()))
                self.assertIn(
                    "It was 5:43 PM EST on Tuesday, December 1, 2026", instructions
                )
                self.assertIn("America/Indiana/Indianapolis", instructions)
                self.assertIn("answer it yourself", instructions)
                if home:
                    self.assertIn(home, instructions)
            self.assertEqual(call.clocked, "5:43 PM EST on Tuesday, December 1, 2026")

    async def test_the_time_is_brought_up_to_date_once_per_new_minute_they_speak_in(
        self,
    ):
        now = [START]
        live = FakeLive()
        call = LiveCall(
            delegate=AsyncMock(),
            approve=AsyncMock(),
            speak=Mock(),
            send=AsyncMock(),
            client=live.client(),
            situation=situation(LAFAYETTE, START, "live"),
            zone="America/Indiana/Indianapolis",
            now=lambda: now[0],
        )
        call.connection = live
        listening = asyncio.ensure_future(call.receive())
        await self.heard(live, call, " What time")
        self.assertEqual(self.clocked(live), [])
        now[0] = START + timedelta(seconds=55)
        await self.heard(live, call, " is it?")
        self.assertEqual(
            self.clocked(live),
            ["The time now: 5:44 PM EST on Tuesday, December 1, 2026."],
        )
        await self.heard(live, call, " And the date?")
        self.assertEqual(len(self.clocked(live)), 1)
        await self.heard(live, call, " [laughs]")
        self.assertEqual(len(self.clocked(live)), 1)
        call.started.set()
        call.reconnecting(SimpleNamespace(close_code=1006, attempt=1, max_attempts=5))
        await self.settle(call)
        self.assertIn("It was 5:43 PM EST", live.starts[-1]["instructions"])
        await self.heard(live, call, " Still there?")
        self.assertEqual(
            self.clocked(live),
            ["The time now: 5:44 PM EST on Tuesday, December 1, 2026."] * 2,
        )
        now[0] = START + timedelta(hours=26)
        await self.heard(live, call, " What day is it?")
        self.assertEqual(
            self.clocked(live)[-1],
            "The time now: 7:43 PM EST on Wednesday, December 2, 2026.",
        )
        self.assertTrue(all(note["delegation_id"] is None for note in live.thinking))
        await live.close()
        await listening

    async def test_a_new_home_moves_the_clock_to_its_time_zone(self):
        now = [START]
        live = FakeLive()
        call = LiveCall(
            delegate=AsyncMock(),
            approve=AsyncMock(),
            speak=Mock(),
            send=AsyncMock(),
            client=live.client(),
            situation=situation(LAFAYETTE, START, "live"),
            zone="America/Indiana/Indianapolis",
            now=lambda: now[0],
        )
        call.connection = live
        phoenix = LAFAYETTE.model_copy(
            update={
                "city": "Phoenix",
                "region": "Arizona",
                "time_zone": "America/Phoenix",
            }
        )
        call.resituate(situation(phoenix, START, "live"), phoenix.time_zone)
        await self.settle(call)
        (moved,) = [note["content"] for note in live.thinking]
        self.assertTrue(moved.startswith(MOVED))
        self.assertIn("It was 3:43 PM MST on Tuesday, December 1, 2026", moved)
        self.assertIn("It was 3:43 PM MST", call.config()["instructions"])
        listening = asyncio.ensure_future(call.receive())
        await self.heard(live, call, " What time is it?")
        self.assertEqual(self.clocked(live), [])
        now[0] = START + timedelta(minutes=1)
        await self.heard(live, call, " Now?")
        self.assertEqual(
            self.clocked(live),
            ["The time now: 3:44 PM MST on Tuesday, December 1, 2026."],
        )
        await live.close()
        await listening

    async def test_a_call_without_a_zone_never_adds_clock_notes(self):
        now = [START]
        live = FakeLive()
        call = LiveCall(
            delegate=AsyncMock(),
            approve=AsyncMock(),
            speak=Mock(),
            send=AsyncMock(),
            client=live.client(),
            now=lambda: now[0],
        )
        call.connection = live
        listening = asyncio.ensure_future(call.receive())
        now[0] = START + timedelta(hours=1)
        await self.heard(live, call, " What time is it?")
        self.assertEqual(live.thinking, [])
        self.assertEqual(call.clocked, "")
        await live.close()
        await listening

    async def settle(self, call: LiveCall) -> None:
        async with asyncio.timeout(5):
            while call.tasks or call.held or call.owed:
                await asyncio.sleep(0.02)

    def requests(self, delegate: AsyncMock) -> list[str]:
        return [entry.args[0] for entry in delegate.await_args_list]

    async def test_each_handoff_carries_the_words_since_the_last_real_reply(self):
        delegate = AsyncMock(side_effect=[("Twelve.", {}), ("Fifteen.", {})])
        live = FakeLive(
            [
                words("input", 1000, " What is seven"),
                words("input", 1200, " plus five?"),
                handoff("first", 1600),
            ]
        )
        call = self.call(live, delegate)
        receiving = asyncio.create_task(call.receive())
        await asyncio.sleep(0.05)
        await self.settle(call)
        await asyncio.sleep(0.5)
        live.events.put_nowait(words("output", 2600, " Mm-hmm."))
        live.events.put_nowait(words("input", 3000, " And plus three?"))
        live.events.put_nowait(handoff("second", 3400))
        await asyncio.sleep(0.05)
        await self.settle(call)
        await live.close()
        await receiving
        self.assertEqual(
            self.requests(delegate),
            [BACKEND_CONTEXT + QUESTION, BACKEND_CONTEXT + "And plus three?"],
        )
        self.assertEqual(
            live.commentary,
            [
                {"delegation_id": "first", "content": outcome("Twelve.")},
                {"delegation_id": "second", "content": outcome("Fifteen.")},
            ],
        )

    async def test_handoff_waits_for_the_last_word_and_a_backchannel_keeps_it(self):
        delegate = AsyncMock(side_effect=[("Twelve.", {}), ("15.", {})])
        live = FakeLive([words("input", 1000, " What is seven plus")])
        call = self.call(live, delegate)
        receiving = asyncio.create_task(call.receive())
        await asyncio.sleep(0.05)
        live.events.put_nowait(handoff("first", 1400))
        live.events.put_nowait(words("output", 1500, " Checking."))
        await asyncio.sleep(0.1)
        live.events.put_nowait(words("input", 1400, " five?"))
        await asyncio.sleep(0.05)
        await self.settle(call)
        live.events.put_nowait(words("input", 4000, " Plus three?"))
        live.events.put_nowait(handoff("second", 4400))
        await asyncio.sleep(0.05)
        await self.settle(call)
        await live.close()
        await receiving
        self.assertEqual(
            self.requests(delegate),
            [BACKEND_CONTEXT + QUESTION, BACKEND_CONTEXT + "Plus three?"],
        )

    async def test_words_after_a_handoff_withdraw_it_into_the_next(self):
        delegate = AsyncMock(return_value=("Done.", {}))
        live = FakeLive([words("input", 1000, " Turn the screen")])
        call = self.call(live, delegate)
        receiving = asyncio.create_task(call.receive())
        await asyncio.sleep(0.05)
        live.events.put_nowait(handoff("first", 1300))
        await asyncio.sleep(0.05)
        live.events.put_nowait(words("input", 2000, " blue please"))
        await asyncio.sleep(0.3)
        live.events.put_nowait(handoff("second", 2600))
        await asyncio.sleep(0.05)
        await self.settle(call)
        await live.close()
        await receiving
        self.assertEqual(
            self.requests(delegate), [BACKEND_CONTEXT + "Turn the screen blue please"]
        )
        self.assertEqual(
            live.thinking[0], {"delegation_id": "first", "content": WITHDRAWN}
        )
        self.assertEqual(
            live.commentary,
            [{"delegation_id": "second", "content": outcome("Done.")}],
        )
        self.assertTrue(call.delegations[0]["withdrawn"])

    async def test_agent_failure_still_answers_the_waiting_handoff(self):
        live = FakeLive(
            [words("input", 1000, " What time is it?"), handoff("only", 1400)]
        )
        call = self.call(live, AsyncMock(side_effect=RuntimeError))
        receiving = asyncio.create_task(call.receive())
        await asyncio.sleep(0.05)
        await self.settle(call)
        await live.close()
        await receiving
        self.assertEqual(
            live.commentary, [{"delegation_id": "only", "content": FAILED}]
        )
        self.assertEqual(call.delegations[0]["error"], "RuntimeError")

    async def spoken_answer_to_ok(self, said: str):
        decided = asyncio.Event()

        async def delegate(request, progress):
            await progress(
                {
                    "type": "approval.request",
                    "run_id": "run",
                    "request_id": "ask",
                    "command": "send an email to Sam",
                }
            )
            await decided.wait()
            return "Not sent.", {}

        approve = AsyncMock(side_effect=lambda *args: decided.set())
        live = FakeLive(
            [words("input", 1000, " Email Sam hello"), handoff("first", 1400)]
        )
        call = self.call(live, delegate, approve)
        receiving = asyncio.create_task(call.receive())
        async with asyncio.timeout(5):
            while not live.commentary:
                await asyncio.sleep(0.02)
        await asyncio.sleep(0.5)
        live.events.put_nowait(words("input", 6000, said))
        live.events.put_nowait(handoff("second", 6400))
        await asyncio.sleep(0.3)
        decided.set()
        await self.settle(call)
        await live.close()
        await receiving
        return approve, live.commentary

    async def test_a_clear_spoken_yes_approves_once_the_question_was_said(self):
        approve, commentary = await self.spoken_answer_to_ok(" Yes, go ahead.")
        self.assertEqual(approve.await_args.args[:3], ("run", "ask", "once"))
        self.assertEqual(approve.await_args.args[3].judged_by, "phrase")
        self.assertEqual(
            commentary[:2],
            [
                {
                    "delegation_id": "first",
                    "content": ok_question("send an email to Sam"),
                },
                {"delegation_id": "second", "content": APPROVED},
            ],
        )
        self.assertEqual(
            ok_question("send an email to Sam"),
            "Update, ask this as is: Slate wants to send an email to Sam. This "
            "sends it as you. Yes or no?",
        )

    async def test_a_yes_counts_only_after_the_whole_question_was_said(self):
        call = self.call(FakeLive(), AsyncMock(), AsyncMock())
        call.connection = None
        call.put_ok("run", "ask", "send an email to Sam")
        call.ok_update.given_ns = time.monotonic_ns()
        first = Words("Slate", 2000, 2600, " Slate wants to send an email")
        call.words.append(first)
        call.question_said(first)
        barge = Words("User", 2700, 2900, " Yes, go ahead.")
        call.words.append(barge)
        self.assertFalse(call.heard_whole_question(3000))
        rest = Words("Slate", 3000, 4200, " to Sam. This sends it as you. Yes or no?")
        call.words.append(rest)
        call.question_said(rest)
        self.assertFalse(call.heard_whole_question(4800))
        call.words.remove(barge)
        after = Words("User", 4400, 4700, " Yes.")
        call.words.append(after)
        self.assertTrue(call.heard_whole_question(4800))

    async def test_a_spoken_no_declines(self):
        approve, commentary = await self.spoken_answer_to_ok(" No, don't.")
        self.assertEqual(approve.await_args.args[:3], ("run", "ask", "deny"))

    async def test_updates_wait_for_a_free_line_and_unheard_ones_are_owed_again(self):
        live = FakeLive(voiced=False)
        call = self.call(live, AsyncMock())
        call.voice_ns = time.monotonic_ns()
        call.say(outcome("Twelve."), "only")
        await asyncio.sleep(0.3)
        self.assertEqual(live.commentary, [])
        await asyncio.sleep(0.7)
        self.assertEqual(
            live.commentary, [{"delegation_id": "only", "content": outcome("Twelve.")}]
        )
        receiving = asyncio.create_task(call.receive())
        live.events.put_nowait(words("input", 5000, " Hello?"))
        await asyncio.sleep(0.05)
        await live.close()
        await receiving
        await self.settle(call)
        self.assertEqual(
            live.commentary[1]["content"], f"{UNSAID} {outcome('Twelve.')}"
        )

    async def test_only_session_errors_end_the_call(self):
        def error(client_event_id):
            return event(
                "error",
                client_event_id=client_event_id,
                error=SimpleNamespace(code="bad", message="rejected"),
            )

        live = FakeLive([error("late-commentary")])
        await live.close()
        await self.call(live, AsyncMock()).receive()
        with self.assertRaisesRegex(RuntimeError, "slate.live: bad"):
            await self.call(FakeLive([error(None)]), AsyncMock()).receive()

    async def test_unrequested_close_ends_the_call_with_its_reason(self):
        call = self.call(FakeLive([closed("expired", 30.0)]), AsyncMock())
        with self.assertRaisesRegex(RuntimeError, "session closed: expired"):
            await call.receive()
        self.assertEqual(call.seconds, 30.0)

    async def test_reconnect_reseeds_the_conversation_and_says_it_dropped(self):
        live = FakeLive()
        call = self.call(live, AsyncMock())
        call.words = [
            Words("User", 0, 900, " What is seven plus five?"),
            Words("Slate", 1000, 1400, " Twelve."),
        ]
        call.session_seconds = 12.0
        call.started.set()
        dropped = SimpleNamespace(close_code=1006, attempt=1, max_attempts=5)
        call.reconnecting(dropped)
        call.reconnecting(SimpleNamespace(**{**vars(dropped), "attempt": 2}))
        await asyncio.gather(*call.tasks)
        self.assertFalse(call.started.is_set())
        self.assertEqual(len(live.starts), 1)
        self.assertEqual(
            live.starts[0]["input"],
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "What is seven plus five?"}
                    ],
                },
                {
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Twelve."}],
                },
            ],
        )
        await live.close()
        await call.receive()
        await self.settle(call)
        self.assertEqual(call.seconds, 16.0)
        self.assertEqual((call.restarting, call.generation), (False, 1))
        self.assertEqual(
            live.commentary, [{"delegation_id": None, "content": BACK_ON_THE_LINE}]
        )

    async def test_microphone_waits_for_the_session_and_hangup_closes_it(self):
        live = FakeLive()
        call = self.call(live, AsyncMock())
        sender = asyncio.create_task(call.send())
        call.push(b"\x01\x00" * 10)
        await asyncio.sleep(0)
        call.started.set()
        call.push(b"\x02\x00" * 10)
        call.hang_up()
        await sender
        self.assertEqual(bytes(live.heard), b"\x02\x00" * 10)
        self.assertEqual(live.events.get_nowait().type, "session.closed")

    async def test_webrtc_call_attaches_a_control_line_and_greets_once_audio_flows(
        self,
    ):
        live = FakeLive()
        call = LiveCall(
            delegate=AsyncMock(),
            approve=AsyncMock(),
            speak=Mock(),
            send=AsyncMock(),
            client=live.client(),
        )
        self.assertEqual(await call.open("offer-sdp"), "answer-sdp")
        created = live.created[0]
        self.assertEqual(created["transport"], {"type": "webrtc", "sdp": "offer-sdp"})
        self.assertNotIn("format", created["session"]["audio"])
        self.assertEqual(
            created["session"]["client"]["data_channel"]["allowed_client_events"], []
        )
        running = asyncio.create_task(call.run())
        quiet = base64.b64encode(bytes(960)).decode()
        live.events.put_nowait(event("session.input_audio.append", audio=quiet))
        live.events.put_nowait(event("session.input_audio.append", audio=quiet))
        live.events.put_nowait(
            event("session.output_audio.delta", delta=base64.b64encode(FILLER))
        )
        await asyncio.sleep(0.05)
        call.hang_up()
        await running
        self.assertEqual(call.transport, "webrtc")
        self.assertEqual(
            live.commentary, [{"delegation_id": None, "content": ON_THE_LINE}]
        )
        call.speak.assert_not_called()
        call.send_event.assert_any_await(
            {
                "type": "live",
                "call_id": call.id,
                "state": "started",
                "transport": "webrtc",
            }
        )

    async def test_webrtc_peer_leaving_ends_the_call_cleanly(self):
        live = FakeLive([closed("connection_lost", 9.0)])
        call = self.call(live, AsyncMock())
        call.session_id = "sess_rtc"
        await call.receive()
        self.assertEqual(call.seconds, 9.0)


class DeviceLiveCallTests(unittest.TestCase):
    def test_device_bridges_16_khz_audio_and_hermes_controls_it_during_a_handoff(
        self,
    ):
        agent = FakeAgent(reply="Twelve.\n---\n7 + 5 = 12", control=True)
        live = FakeLive(ask_after=RATE)

        def receipt(command):
            return {
                "type": "receipt",
                "request_id": command["request_id"],
                "operation": "set_orb",
                "revision": 3,
                "state": 1,
                "color": "#112233",
                "radius": 30.0,
                "text": "",
                "custom": True,
            }

        events, audio = [], b""
        with (
            cloud(agent) as client,
            patch(
                "slate.voice.session.LiveCall", partial(LiveCall, client=live.client())
            ),
        ):
            with client.websocket_connect("/api/device/socket", headers=AUTH) as socket:
                socket.send_text(
                    json.dumps({"type": "hello", "rate": RATE, "speaker_rate": RATE})
                )
                socket.send_text(json.dumps({"type": "live"}))
                started = json.loads(socket.receive_text())
                self.assertEqual(started["state"], "started")
                socket.send_text(json.dumps({"type": "start"}))
                for _ in range(40):
                    socket.send_bytes(b"\x10\x00" * 320)
                while not any("Twelve" in e.get("text", "") for e in events):
                    message = socket.receive()
                    if message.get("bytes") is not None:
                        audio += message["bytes"]
                        continue
                    events.append(json.loads(message["text"]))
                    if events[-1]["type"] == "command":
                        socket.send_text(json.dumps(receipt(events[-1])))
                socket.send_text(json.dumps({"type": "hangup"}))
                while events[-1]["type"] != "live":
                    message = socket.receive()
                    if message.get("text") is not None:
                        events.append(json.loads(message["text"]))
                reports = client.get("/api/voice/reports", headers=AUTH).json()
                report = reports[started["call_id"]]
                denied = client.get("/api/voice/reports").status_code
        self.assertEqual(denied, 401)
        self.assertEqual(live.starts[0]["audio"]["format"]["rate"], RATE)
        handed = report["delegations"][0]
        self.assertEqual(handed["reply"], "Twelve.")
        self.assertIn("agent", handed)
        self.assertEqual(report["seconds"], 4.0)
        ended = events[-1]
        self.assertEqual((ended["state"], ended["seconds"]), ("ended", 4.0))
        self.assertNotIn("error", ended)
        self.assertTrue(audio.startswith(FILLER))
        self.assertEqual(bytes(live.heard), b"\x10\x00" * 320 * 40)
        self.assertEqual(agent.messages, [BACKEND_CONTEXT + QUESTION])
        self.assertEqual(agent.receipts[0][0], 200)
        self.assertEqual(
            live.commentary,
            [
                {"delegation_id": None, "content": ON_THE_LINE},
                {"delegation_id": "only", "content": outcome("Twelve.")},
            ],
        )
        kinds = [e["type"] for e in events]
        self.assertNotIn("turn", kinds)
        self.assertEqual(kinds.count("heard"), 1)
        self.assertTrue(
            all(e["call_id"] == started["call_id"] for e in events if "call_id" in e)
        )
        tool = next(e for e in events if e["type"] == "tool")
        self.assertEqual(tool["tool"], "slate agent")

    def test_a_device_call_opens_with_the_local_time_date_and_zone(self):
        live = FakeLive()
        with (
            cloud(FakeAgent()) as client,
            patch(
                "slate.voice.session.LiveCall", partial(LiveCall, client=live.client())
            ),
        ):
            with client.websocket_connect("/api/device/socket", headers=AUTH) as socket:
                socket.send_text(json.dumps({"type": "hello", "rate": RATE}))
                socket.send_text(json.dumps({"type": "live"}))
                started = json.loads(socket.receive_text())
                socket.send_text(json.dumps({"type": "hangup"}))
                while json.loads(socket.receive_text())["type"] != "live":
                    continue
        self.assertEqual(started["state"], "started")
        instructions = live.starts[0]["instructions"]
        self.assertTrue(instructions.startswith(INSTRUCTIONS.rstrip()))
        self.assertIn(default_zone(), instructions)
        self.assertRegex(
            instructions,
            r"It was \d{1,2}:\d{2} [AP]M \w+ on \w+day, \w+ \d{1,2}, \d{4} when",
        )
        self.assertNotIn("You have no clock", instructions)
        self.assertTrue(re.search(re.escape(CLOCK), instructions))

    def test_device_socket_carries_a_webrtc_offer_and_its_answer(self):
        live = FakeLive()
        with (
            cloud(FakeAgent()) as client,
            patch(
                "slate.voice.session.LiveCall", partial(LiveCall, client=live.client())
            ),
        ):
            with client.websocket_connect("/api/device/socket", headers=AUTH) as socket:
                socket.send_text(json.dumps({"type": "hello", "rate": 48_000}))
                socket.send_text(json.dumps({"type": "live", "sdp": "offer-sdp"}))
                answer = json.loads(socket.receive_text())
                started = json.loads(socket.receive_text())
                socket.send_bytes(b"\x10\x00" * 320)
                socket.send_text(json.dumps({"type": "hangup"}))
                ended = json.loads(socket.receive_text())
        self.assertEqual(
            {key: answer[key] for key in ("state", "sdp")},
            {"state": "answer", "sdp": "answer-sdp"},
        )
        self.assertEqual(
            (started["state"], started["transport"], started["call_id"]),
            ("started", "webrtc", answer["call_id"]),
        )
        self.assertEqual(live.created[0]["transport"]["sdp"], "offer-sdp")
        self.assertEqual(live.heard, bytearray())
        self.assertEqual(ended["state"], "ended")
        self.assertNotIn("error", ended)


if __name__ == "__main__":
    unittest.main()
