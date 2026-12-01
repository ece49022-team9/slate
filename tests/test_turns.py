import os
import shutil
import subprocess
import tempfile
import unittest
from collections import deque
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st
from slate.turns import (
    RESTING,
    Action,
    Event,
    Gesture,
    Machine,
    Origin,
    Settings,
    State,
)

ROOT = Path(__file__).resolve().parents[1]
SPEECH = -30.0
ROOM = -70.0
FRAME = 20
QUIET_STATES = (*RESTING, State.LIVE)
NEVER_ARMED = (State.LISTENING, State.SPEAKING, State.MUTED, State.LIVE)


class Harness:
    def __init__(self) -> None:
        self.directory = tempfile.TemporaryDirectory(prefix="slate-turn-host-")
        cxx = os.environ.get("CXX") or shutil.which("clang++") or shutil.which("g++")
        if cxx is None:
            raise RuntimeError("slate.test: no C++ compiler; install clang or gcc")
        binary = Path(self.directory.name) / "turn"
        subprocess.run(
            [
                cxx,
                "-std=c++17",
                "-O1",
                "-Wall",
                "-Wextra",
                "-Werror",
                "-ffp-contract=off",
                f"-I{ROOT / 'firmware/main'}",
                str(ROOT / "tests/firmware_host/turn_harness.cpp"),
                str(ROOT / "firmware/main/turn_machine.cpp"),
                "-o",
                str(binary),
            ],
            check=True,
        )
        self.binary = binary

    def run(self, steps: list[tuple]) -> list[str]:
        lines = []
        for step in steps:
            kind = step[0]
            if kind == "e":
                lines.append(f"e {int(step[1])} {step[2]}")
            elif kind == "a":
                lines.append(f"a {step[1]!r} {step[2]}")
            elif kind == "t":
                lines.append(f"t {step[1]}")
            elif kind == "b":
                lines.append(f"b {int(step[1])} {step[2]}")
            else:
                lines.append(f"f {int(step[1])} {step[2]}")
        result = subprocess.run(
            [str(self.binary)],
            input="\n".join(lines) + "\nq\n",
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.splitlines()

    def close(self) -> None:
        self.directory.cleanup()


harness: Harness | None = None


def setUpModule() -> None:
    global harness
    harness = Harness()


def tearDownModule() -> None:
    if harness is not None:
        harness.close()


def python_run(steps: list[tuple]) -> list[str]:
    machine = Machine()
    lines = []
    for step in steps:
        kind = step[0]
        if kind == "e":
            out = machine.event(step[1], step[2])
        elif kind == "a":
            out = machine.audio(step[1], step[2])
        elif kind == "t":
            out = machine.tick(step[1])
        else:
            out = machine.force(step[1], step[2])
        lines.append(
            f"{int(out.before)} {int(out.after)} {int(out.actions)} {int(out.origin)} "
            f"{int(machine.muted)} {int(machine.online)} {int(machine.approval)} "
            f"{int(machine.heard)} {int(machine.wake_armed)} {int(machine.held)} "
            f"{int(machine.answer_window)} "
            f"{float(machine.floor):.9g}"
        )
    return lines


def apply(machine: Machine, step: tuple):
    kind = step[0]
    if kind == "e":
        return machine.event(step[1], step[2])
    if kind == "a":
        return machine.audio(step[1], step[2])
    if kind == "t":
        return machine.tick(step[1])
    return machine.force(step[1], step[2])


@st.composite
def traces(draw, max_steps: int = 120):
    now = draw(st.sampled_from([0, 1000, 0xFFFFFFFF - 20_000]))
    steps = []
    for _ in range(draw(st.integers(1, max_steps))):
        step = draw(st.sampled_from([0, FRAME, FRAME, FRAME, 100, 300, 1000, 6000]))
        now = (now + step) & 0xFFFFFFFF
        choice = draw(st.integers(0, 9))
        if choice < 4:
            steps.append(("e", draw(st.sampled_from(list(Event))), now))
        elif choice < 8:
            level = draw(
                st.one_of(
                    st.sampled_from([SPEECH, ROOM, -50.0, -45.0, -120.0]),
                    st.floats(-110, 0, allow_nan=False, width=32),
                )
            )
            steps.append(("a", float(level), now))
        elif choice < 9:
            steps.append(("t", now))
        else:
            steps.append(("f", draw(st.sampled_from(list(State))), now))
    return steps


def settle(machine: Machine, now: int, limit_ms: int = 200_000) -> tuple[State, int]:
    for _ in range(limit_ms // FRAME):
        if machine.state in QUIET_STATES:
            return machine.state, now
        now = (now + FRAME) & 0xFFFFFFFF
        machine.audio(ROOM, now)
        machine.tick(now)
    return machine.state, now


class DeviceAgreesWithSpec(unittest.TestCase):
    @settings(max_examples=300, deadline=None)
    @given(traces())
    def test_firmware_matches_python_twin(self, steps):
        assert harness is not None
        self.assertEqual(harness.run(steps), python_run(steps))


def press_pattern(levels: list[tuple[bool, int]]) -> list[tuple]:
    now = 0
    steps = []
    for pressed, ms in levels:
        for _ in range(max(1, ms // 10)):
            now += 10
            steps.append(("b", pressed, now))
    return steps


def python_buttons(steps: list[tuple]) -> list[str]:
    gesture = Gesture()
    out = []
    for _, pressed, now in steps:
        event = gesture.step(pressed, now)
        out.append("button none" if event is None else f"button {int(event)}")
    return out


def events(steps: list[tuple]) -> list[Event]:
    gesture = Gesture()
    found = []
    for _, pressed, now in steps:
        event = gesture.step(pressed, now)
        if event is not None and event != Event.DOWN:
            found.append(event)
    return found


class ButtonGestures(unittest.TestCase):
    @settings(max_examples=300, deadline=None)
    @given(st.lists(st.tuples(st.booleans(), st.integers(0, 1500)), max_size=30))
    def test_firmware_matches_python_twin(self, levels):
        assert harness is not None
        steps = press_pattern([(False, 50), *levels])
        self.assertEqual(harness.run(steps), python_buttons(steps))

    def test_quick_press(self):
        self.assertEqual(
            events(press_pattern([(False, 100), (True, 150), (False, 600)])),
            [Event.PRESS],
        )

    def test_double_press(self):
        pattern = [(False, 100), (True, 120), (False, 150), (True, 120), (False, 600)]
        self.assertEqual(events(press_pattern(pattern)), [Event.PRESS, Event.DOUBLE])

    def test_two_slow_presses_are_two_presses(self):
        pattern = [(False, 100), (True, 120), (False, 700), (True, 120), (False, 600)]
        self.assertEqual(events(press_pattern(pattern)), [Event.PRESS, Event.PRESS])

    def test_hold_and_release(self):
        self.assertEqual(
            events(press_pattern([(False, 100), (True, 2000), (False, 300)])),
            [Event.HOLD, Event.RELEASE],
        )

    def test_press_held_through_boot_does_nothing_until_released(self):
        self.assertEqual(
            events(
                press_pattern([(True, 3000), (False, 300), (True, 100), (False, 600)])
            ),
            [Event.PRESS],
        )

    def test_bounce_shorter_than_debounce_is_ignored(self):
        pattern = [(False, 100), (True, 10), (False, 10), (True, 10), (False, 600)]
        self.assertEqual(events(press_pattern(pattern)), [])


class StateMachineProperties(unittest.TestCase):
    @settings(max_examples=400, deadline=None)
    @given(traces())
    def test_never_stuck_without_input(self, steps):
        machine = Machine()
        now = 0
        for step in steps:
            apply(machine, step)
            now = step[-1]
        state, _ = settle(machine, now)
        self.assertIn(state, QUIET_STATES)

    @settings(max_examples=400, deadline=None)
    @given(traces(), st.sampled_from([Event.PRESS, Event.HOLD, Event.DOUBLE]))
    def test_button_always_does_something(self, steps, button):
        machine = Machine()
        for step in steps:
            apply(machine, step)
        if machine.held and button in (Event.PRESS, Event.HOLD):
            button = Event.RELEASE
        before = (machine.state, machine.muted, machine.approval, machine.held)
        out = machine.event(button, (steps[-1][-1] + FRAME) & 0xFFFFFFFF)
        after = (machine.state, machine.muted, machine.approval, machine.held)
        self.assertTrue(out.changed or out.actions or before != after, before)

    @settings(max_examples=400, deadline=None)
    @given(traces())
    def test_mic_opens_only_on_a_local_trigger(self, steps):
        machine = Machine()
        for step in steps:
            was_uploading = machine.uploading
            before = machine.state
            muted = machine.muted
            windowed = machine.answer_window
            out = apply(machine, step)
            if machine.uploading and not was_uploading:
                trigger = step[0] == "e" and step[1] in (
                    Event.WAKE,
                    Event.HOLD,
                    Event.LIVE_STARTED,
                )
                forced = step[0] == "f" and step[1] == State.LISTENING
                onset = step[0] == "a" and (
                    before == State.FOLLOW_UP or (before == State.APPROVAL and windowed)
                )
                self.assertTrue(trigger or forced or onset, (step, before))
                if step[0] == "e" and step[1] == Event.WAKE:
                    self.assertFalse(muted)
                if onset:
                    expected = (
                        Origin.APPROVAL
                        if before == State.APPROVAL
                        else Origin.FOLLOW_UP
                    )
                    self.assertEqual(out.origin, expected)
                    self.assertIn(Action.SEND_PREROLL, out.actions)
                    if before == State.APPROVAL:
                        self.assertTrue(machine.approval)
            entered = machine.state == State.FOLLOW_UP and before != State.FOLLOW_UP
            if entered and step[0] != "f":
                self.assertIn(before, (State.SPEAKING, State.THINKING))
                self.assertFalse(machine.muted)

    @settings(max_examples=400, deadline=None)
    @given(traces())
    def test_wake_word_never_armed_while_talking_or_muted(self, steps):
        machine = Machine()
        for step in steps:
            apply(machine, step)
            if machine.state in NEVER_ARMED or machine.muted:
                self.assertFalse(machine.wake_armed)

    def test_every_state_is_reachable(self):
        inputs = [("e", event) for event in Event] + [
            ("speech",),
            ("room",),
            ("t", 0),
        ]
        seen = {State.IDLE}
        queue = deque([[]])
        while queue and len(seen) < len(State):
            path = queue.popleft()
            if len(path) > 6:
                continue
            for item in inputs:
                trace = path + [item]
                machine = Machine()
                now = 0
                for step in trace:
                    if step[0] == "speech":
                        now = speak(machine, now, 600)
                    elif step[0] == "room":
                        now = speak(machine, now, 1000, ROOM)
                    elif step[0] == "t":
                        now += 10_000
                        apply(machine, ("t", now))
                    else:
                        now += 400
                        apply(machine, (step[0], step[1], now))
                if machine.state not in seen:
                    seen.add(machine.state)
                    queue.append(trace)
                elif len(trace) < 4:
                    queue.append(trace)
        self.assertEqual(seen, set(State))


def speak(machine: Machine, now: int, ms: int, level: float = SPEECH) -> int:
    for _ in range(ms // FRAME):
        now += FRAME
        machine.audio(level, now)
        machine.tick(now)
    return now


def answered(origin_event: Event = Event.WAKE) -> tuple[Machine, int]:
    machine = Machine()
    machine.event(origin_event, 0)
    now = speak(machine, 0, 1000)
    now = speak(machine, now, 800, ROOM)
    assert machine.state == State.THINKING, machine.state
    machine.event(Event.REPLY_AUDIO, now + 800)
    machine.event(Event.REPLY_DONE, now + 3000)
    return machine, now + 3000


class Scenarios(unittest.TestCase):
    def test_second_hey_slate_right_after_an_answer_starts_a_turn(self):
        machine, now = answered()
        self.assertEqual(machine.state, State.FOLLOW_UP)
        self.assertFalse(machine.wake_armed)
        self.assertFalse(machine.event(Event.WAKE, now + 300).changed)
        out = machine.event(Event.WAKE, now + 360)
        self.assertEqual(out.after, State.LISTENING)
        self.assertEqual(out.origin, Origin.WAKE)

    def test_follow_up_speech_opens_a_turn_without_the_wake_word(self):
        machine, now = answered()
        now = speak(machine, now, 300, ROOM)
        start = now
        while machine.state == State.FOLLOW_UP:
            now += FRAME
            out = machine.audio(SPEECH, now)
        self.assertEqual(machine.state, State.LISTENING)
        self.assertEqual(out.origin, Origin.FOLLOW_UP)
        self.assertIn(Action.SEND_PREROLL, out.actions)
        self.assertEqual(now - start, 160)

    def test_far_room_speech_in_the_window_sends_nothing(self):
        machine, now = answered()
        now = speak(machine, now, 3000, -45.0)
        self.assertEqual(machine.state, State.FOLLOW_UP)
        self.assertFalse(machine.uploading)

    def test_own_voice_tail_in_the_guard_does_not_open_a_turn(self):
        machine, now = answered()
        now = speak(machine, now, 300, SPEECH)
        self.assertEqual(machine.state, State.FOLLOW_UP)

    def test_follow_up_closes_after_the_window(self):
        machine, now = answered()
        end = speak(machine, now, 5280, ROOM)
        self.assertEqual(machine.state, State.FOLLOW_UP)
        speak(machine, end, 20, ROOM)
        self.assertEqual(machine.state, State.IDLE)

    def test_question_gets_a_longer_window(self):
        machine = Machine()
        machine.event(Event.WAKE, 0)
        now = speak(machine, 0, 600)
        now = speak(machine, now, 800, ROOM)
        machine.event(Event.EXPECTS_REPLY, now)
        machine.event(Event.REPLY_AUDIO, now)
        machine.event(Event.REPLY_DONE, now + 2000)
        self.assertEqual(machine.window_ends_ms(), now + 2000 + 300 + 8000)

    def test_end_of_turn_waits_by_hint(self):
        for hint, expected in (
            (None, 800),
            (Event.HINT_DONE, 300),
            (Event.HINT_PENDING, 2000),
        ):
            machine = Machine()
            machine.event(Event.WAKE, 0)
            now = speak(machine, 0, 800)
            if hint is not None:
                machine.event(hint, now)
            start = now
            while machine.state == State.LISTENING:
                now += FRAME
                machine.audio(ROOM, now)
            self.assertEqual((hint, now - start), (hint, expected))

    def test_late_done_hint_ends_the_turn_at_once(self):
        machine = Machine()
        machine.event(Event.WAKE, 0)
        now = speak(machine, 0, 800)
        now = speak(machine, now, 400, ROOM)
        self.assertEqual(machine.state, State.LISTENING)
        out = machine.event(Event.HINT_DONE, now)
        self.assertEqual(out.after, State.THINKING)
        self.assertIn(Action.END_TURN, out.actions)

    def test_no_speech_after_the_wake_word_returns_to_idle(self):
        machine = Machine()
        machine.event(Event.WAKE, 0)
        speak(machine, 0, 4980, ROOM)
        self.assertEqual(machine.state, State.LISTENING)
        out = machine.tick(5000)
        self.assertEqual(out.after, State.IDLE)
        self.assertIn(Action.CANCEL_TURN, out.actions)

    def test_quick_press_while_speaking_dismisses(self):
        machine, now = answered()
        machine.event(Event.WAKE, now + 400)
        now = speak(machine, now, 600)
        now = speak(machine, now, 800, ROOM)
        machine.event(Event.REPLY_AUDIO, now + 500)
        out = machine.event(Event.PRESS, now + 900)
        self.assertEqual(out.after, State.IDLE)
        self.assertIn(Action.STOP_SPEECH, out.actions)

    def test_hold_while_speaking_stops_and_talks_until_release(self):
        machine, now = answered()
        machine.event(Event.WAKE, now + 400)
        now = speak(machine, now, 600)
        now = speak(machine, now, 800, ROOM)
        machine.event(Event.REPLY_AUDIO, now + 500)
        out = machine.event(Event.HOLD, now + 900)
        self.assertEqual(out.after, State.LISTENING)
        self.assertIn(Action.STOP_SPEECH, out.actions)
        self.assertIn(Action.OPEN_TURN, out.actions)
        now = speak(machine, now + 900, 1000)
        now = speak(machine, now, 1500, ROOM)
        self.assertEqual(machine.state, State.LISTENING)
        out = machine.event(Event.RELEASE, now)
        self.assertEqual(out.after, State.THINKING)
        self.assertIn(Action.RELEASE_TAIL, out.actions)

    def test_quick_press_in_idle_only_hints(self):
        machine = Machine()
        out = machine.event(Event.PRESS, 0)
        self.assertEqual((out.before, out.after), (State.IDLE, State.IDLE))
        self.assertEqual(out.actions, Action.HINT)

    def test_double_press_mutes_and_unmutes(self):
        machine = Machine()
        out = machine.event(Event.DOUBLE, 0)
        self.assertEqual(out.after, State.MUTED)
        self.assertFalse(machine.wake_armed)
        out = machine.event(Event.DOUBLE, 1000)
        self.assertEqual(out.after, State.IDLE)
        self.assertIn(Action.UNMUTE, out.actions)

    def test_room_noise_spikes_do_not_hold_a_turn_open(self):
        machine = Machine()
        machine.event(Event.WAKE, 0)
        now = speak(machine, 0, 800)
        start = now
        for index in range(200):
            now += FRAME
            machine.audio(-30.0 if index % 7 == 3 else ROOM, now)
            if machine.state != State.LISTENING:
                break
        self.assertEqual(machine.state, State.THINKING)
        self.assertLessEqual(now - start, 1000)

    def test_approval_waits_for_the_button_and_speech_never_approves(self):
        machine = Machine()
        machine.event(Event.WAKE, 0)
        now = speak(machine, 0, 600)
        now = speak(machine, now, 800, ROOM)
        machine.event(Event.APPROVAL_OPENED, now)
        machine.event(Event.REPLY_AUDIO, now)
        machine.event(Event.REPLY_DONE, now + 1000)
        self.assertEqual(machine.state, State.APPROVAL)
        now = speak(machine, now + 1000, 3000, SPEECH)
        self.assertEqual(machine.state, State.APPROVAL)
        machine.event(Event.HOLD, now)
        self.assertEqual(machine.tick(now + 980).actions, Action.NONE)
        ready = machine.tick(now + 1000)
        self.assertEqual(
            (ready.after, ready.actions), (State.APPROVAL, Action.APPROVE_READY)
        )
        out = machine.event(Event.RELEASE, now + 1200)
        self.assertIn(Action.APPROVE, out.actions)
        self.assertEqual(out.after, State.IDLE)

    def test_holding_through_an_approval_to_power_off_never_approves(self):
        machine = Machine()
        machine.event(Event.APPROVAL_OPENED, 0)
        machine.event(Event.HOLD, 100)
        for now in range(120, 6200, 20):
            self.assertNotIn(Action.APPROVE, machine.tick(now).actions)
        out = machine.event(Event.RELEASE, 6200)
        self.assertEqual(out.after, State.APPROVAL)
        self.assertTrue(machine.approval)

    def asked(self, expect=True):
        machine = Machine()
        machine.event(Event.WAKE, 0)
        now = speak(machine, 0, 800)
        now = speak(machine, now, 800, ROOM)
        machine.event(Event.APPROVAL_OPENED, now)
        machine.event(Event.REPLY_AUDIO, now + 100)
        if expect:
            machine.event(Event.ANSWER_EXPECTED, now + 200)
        out = machine.event(Event.REPLY_DONE, now + 2000)
        return machine, now + 2000, out

    def test_a_spoken_approval_question_opens_an_answer_window(self):
        machine, now, out = self.asked()
        self.assertEqual(out.after, State.APPROVAL)
        self.assertTrue(machine.answer_window)
        self.assertTrue(machine.hearing_locally)
        self.assertFalse(machine.uploading)
        now = speak(machine, now, 400, ROOM)
        start = now
        while machine.state == State.APPROVAL:
            now += FRAME
            out = machine.audio(SPEECH, now)
        self.assertEqual(out.after, State.LISTENING)
        self.assertEqual(out.origin, Origin.APPROVAL)
        self.assertIn(Action.SEND_PREROLL, out.actions)
        self.assertTrue(machine.approval)
        self.assertEqual(now - start, 160)

    def test_the_answer_window_closes_quietly_and_the_card_stays(self):
        machine, now, _ = self.asked()
        now = speak(machine, now, 8280, ROOM)
        self.assertTrue(machine.answer_window)
        now = speak(machine, now, 40, ROOM)
        self.assertFalse(machine.answer_window)
        self.assertEqual(machine.state, State.APPROVAL)
        now = speak(machine, now, 1000, SPEECH)
        self.assertEqual(machine.state, State.APPROVAL)

    def test_no_answer_window_without_the_servers_request(self):
        machine, now, out = self.asked(expect=False)
        self.assertEqual(out.after, State.APPROVAL)
        self.assertFalse(machine.answer_window)
        now = speak(machine, now, 2000, SPEECH)
        self.assertEqual(machine.state, State.APPROVAL)

    def test_a_talked_over_question_opens_no_answer_window(self):
        machine = Machine()
        machine.event(Event.WAKE, 0)
        now = speak(machine, 0, 800)
        now = speak(machine, now, 800, ROOM)
        machine.event(Event.APPROVAL_OPENED, now)
        machine.event(Event.REPLY_AUDIO, now + 100)
        machine.event(Event.ANSWER_EXPECTED, now + 200)
        out = machine.event(Event.PRESS, now + 500)
        self.assertEqual(out.after, State.APPROVAL)
        self.assertIn(Action.STOP_SPEECH, out.actions)
        self.assertFalse(machine.answer_window)
        speak(machine, now + 500, 2000, SPEECH)
        self.assertEqual(machine.state, State.APPROVAL)

    def test_the_button_still_answers_inside_the_window(self):
        machine, now, _ = self.asked()
        machine.event(Event.HOLD, now + 500)
        speak(machine, now + 500, 600, SPEECH)
        self.assertEqual(machine.state, State.APPROVAL)
        out = machine.event(Event.RELEASE, now + 1700)
        self.assertIn(Action.APPROVE, out.actions)
        machine, now, _ = self.asked()
        out = machine.event(Event.PRESS, now + 500)
        self.assertIn(Action.DECLINE, out.actions)

    def test_the_wake_word_in_the_window_starts_a_new_turn_that_replaces_it(self):
        machine, now, _ = self.asked()
        out = machine.event(Event.WAKE, now + 1000)
        self.assertEqual((out.after, out.origin), (State.LISTENING, Origin.WAKE))
        self.assertFalse(machine.approval)

    def test_muted_devices_get_no_answer_window(self):
        machine = Machine()
        machine.event(Event.DOUBLE, 0)
        machine.event(Event.APPROVAL_OPENED, 100)
        machine.event(Event.ANNOUNCEMENT, 200)
        machine.event(Event.ANSWER_EXPECTED, 300)
        out = machine.event(Event.REPLY_DONE, 2000)
        self.assertEqual(out.after, State.MUTED)
        self.assertFalse(machine.answer_window)

    def test_a_second_ask_opens_the_window_again(self):
        machine, now, _ = self.asked()
        now = speak(machine, now, 400, ROOM)
        now = speak(machine, now, 600, SPEECH)
        now = speak(machine, now, 800, ROOM)
        self.assertEqual(machine.state, State.THINKING)
        machine.event(Event.REPLY_AUDIO, now + 300)
        machine.event(Event.ANSWER_EXPECTED, now + 400)
        out = machine.event(Event.REPLY_DONE, now + 1500)
        self.assertEqual(out.after, State.APPROVAL)
        self.assertTrue(machine.answer_window)

    def test_an_announced_approval_opens_the_window_too(self):
        machine = Machine()
        machine.event(Event.APPROVAL_OPENED, 0)
        machine.event(Event.ANNOUNCEMENT, 100)
        machine.event(Event.ANSWER_EXPECTED, 200)
        out = machine.event(Event.REPLY_DONE, 3000)
        self.assertEqual(out.after, State.APPROVAL)
        self.assertTrue(machine.answer_window)

    def test_short_hold_on_an_approval_declines(self):
        machine = Machine()
        machine.event(Event.APPROVAL_OPENED, 0)
        machine.event(Event.HOLD, 100)
        out = machine.event(Event.RELEASE, 600)
        self.assertIn(Action.DECLINE, out.actions)
        self.assertEqual(out.after, State.IDLE)

    def test_muted_hold_gives_one_turn_and_returns_to_muted(self):
        machine = Machine()
        machine.event(Event.DOUBLE, 0)
        self.assertEqual(machine.state, State.MUTED)
        self.assertFalse(machine.event(Event.WAKE, 10).changed)
        machine.event(Event.HOLD, 20)
        now = speak(machine, 20, 600)
        out = machine.event(Event.RELEASE, now)
        self.assertEqual(out.after, State.THINKING)
        machine.event(Event.REPLY_AUDIO, now)
        out = machine.event(Event.REPLY_DONE, now + 1000)
        self.assertEqual(out.after, State.MUTED)

    def test_requirement_6_physical_mute_unmute_and_stop(self):
        machine, now = answered()
        machine.event(Event.WAKE, now + 400)
        now = speak(machine, now, 600)
        now = speak(machine, now, 800, ROOM)
        machine.event(Event.REPLY_AUDIO, now)
        stop = machine.event(Event.PRESS, now + 100)
        self.assertIn(Action.STOP_SPEECH, stop.actions)
        mute = machine.event(Event.DOUBLE, now + 300)
        self.assertEqual((mute.after, machine.muted), (State.MUTED, True))
        self.assertFalse(machine.wake_armed)
        unmute = machine.event(Event.DOUBLE, now + 2000)
        self.assertEqual((unmute.after, machine.muted), (State.IDLE, False))

    def test_nothing_remote_opens_the_mic_while_muted(self):
        remote = [
            event
            for event in Event
            if event not in (Event.PRESS, Event.HOLD, Event.RELEASE, Event.DOUBLE)
        ]
        for event in remote:
            machine = Machine()
            machine.event(Event.DOUBLE, 0)
            for when in range(1, 40):
                machine.event(event, when * 100)
                machine.audio(SPEECH, when * 100 + 20)
                machine.tick(when * 100 + 40)
                self.assertFalse(machine.uploading, event)

    def test_muted_hold_can_be_switched_to_never_open_the_mic(self):
        machine = Machine(Settings(muted_hold_turn=False))
        machine.event(Event.DOUBLE, 0)
        out = machine.event(Event.HOLD, 100)
        self.assertEqual(out.after, State.MUTED)
        self.assertEqual(out.actions, Action.HINT)
        self.assertFalse(machine.uploading)

    def test_stop_listening_by_voice_mutes_after_the_reply(self):
        machine, now = answered()
        machine.event(Event.WAKE, now + 400)
        now = speak(machine, now, 600)
        now = speak(machine, now, 800, ROOM)
        machine.event(Event.REPLY_AUDIO, now)
        machine.event(Event.REMOTE_MUTE, now + 10)
        self.assertEqual(machine.state, State.SPEAKING)
        out = machine.event(Event.REPLY_DONE, now + 1500)
        self.assertEqual(out.after, State.MUTED)
        self.assertFalse(machine.wake_armed)

    def test_quiet_live_call_hangs_up_by_itself(self):
        machine = Machine()
        machine.event(Event.LIVE_STARTED, 0)
        now = speak(machine, 0, 59_980, ROOM)
        self.assertEqual(machine.state, State.LIVE)
        out = machine.audio(ROOM, now + FRAME)
        self.assertEqual(out.after, State.IDLE)
        self.assertIn(Action.HANG_UP, out.actions)

    def test_late_reply_after_a_press_does_not_fake_speaking(self):
        machine, now = answered()
        machine.event(Event.WAKE, now + 400)
        now = speak(machine, now + 400, 600)
        now = speak(machine, now, 800, ROOM)
        machine.event(Event.REPLY_AUDIO, now)
        machine.event(Event.PRESS, now + 100)
        out = machine.event(Event.REPLY_AUDIO, now + 120)
        self.assertEqual(out.after, State.IDLE)

    def test_button_down_stops_speech_before_the_hold_opens_the_mic(self):
        machine, now = answered()
        machine.event(Event.WAKE, now + 400)
        now = speak(machine, now + 400, 600)
        now = speak(machine, now, 800, ROOM)
        machine.event(Event.REPLY_AUDIO, now)
        down = machine.event(Event.DOWN, now + 100)
        self.assertEqual(down.actions, Action.STOP_SPEECH)
        self.assertFalse(machine.uploading)
        hold = machine.event(Event.HOLD, now + 400)
        self.assertEqual(hold.after, State.LISTENING)

    def test_held_turn_ignores_a_done_hint_and_short_pauses(self):
        machine = Machine()
        machine.event(Event.HOLD, 0)
        now = speak(machine, 0, 800)
        machine.event(Event.HINT_DONE, now)
        now = speak(machine, now, 3900, ROOM)
        self.assertEqual(machine.state, State.LISTENING)
        now = speak(machine, now, 120, ROOM)
        self.assertEqual(machine.state, State.THINKING)

    def test_held_turn_with_a_pause_mid_sentence_stays_one_turn(self):
        machine = Machine()
        machine.event(Event.HOLD, 0)
        now = speak(machine, 0, 1500)
        now = speak(machine, now, 1200, ROOM)
        now = speak(machine, now, 1500)
        now = speak(machine, now, 200, ROOM)
        self.assertEqual(machine.state, State.LISTENING)
        out = machine.event(Event.RELEASE, now)
        self.assertEqual(out.after, State.THINKING)

    def test_done_hint_is_dropped_when_speech_resumes(self):
        machine = Machine()
        machine.event(Event.WAKE, 0)
        now = speak(machine, 0, 800)
        machine.event(Event.HINT_DONE, now)
        now = speak(machine, now, 200)
        now = speak(machine, now, 400, ROOM)
        self.assertEqual(machine.state, State.LISTENING)

    def test_a_noisy_room_still_ends_the_turn(self):
        machine = Machine()
        machine.event(Event.WAKE, 0)
        now = speak(machine, 0, 1500, -48.0)
        now = speak(machine, now, 800, -20.0)
        now = speak(machine, now, 3000, -48.0)
        self.assertEqual(machine.state, State.THINKING)

    def test_follow_up_opens_in_a_loud_room_when_speech_clears_it(self):
        machine = Machine()
        machine.event(Event.WAKE, 0)
        now = speak(machine, 0, 3000, -42.0)
        now = speak(machine, now, 1200, -31.0)
        now = speak(machine, now, 3000, -42.0)
        self.assertEqual(machine.state, State.THINKING)
        machine.event(Event.REPLY_AUDIO, now)
        out = machine.event(Event.REPLY_DONE, now + 1000)
        self.assertEqual(out.after, State.FOLLOW_UP)
        now = speak(machine, now + 1000, 400, -42.0)
        now = speak(machine, now, 400, -31.0)
        self.assertEqual(machine.state, State.LISTENING)

    def test_follow_up_is_skipped_when_speech_barely_clears_the_room(self):
        machine = Machine(Settings(follow_snr_db=12.0))
        machine.event(Event.WAKE, 0)
        now = speak(machine, 0, 3000, -45.0)
        now = speak(machine, now, 800, -36.0)
        now = speak(machine, now, 3000, -45.0)
        self.assertEqual(machine.state, State.THINKING)
        machine.event(Event.REPLY_AUDIO, now)
        out = machine.event(Event.REPLY_DONE, now + 1000)
        self.assertEqual(out.after, State.IDLE)

    def test_tv_quieter_than_the_user_does_not_open_a_follow_up(self):
        machine, now = answered()
        now = speak(machine, now, 300, ROOM)
        for _ in range(100):
            now += FRAME
            machine.audio(-39.0 if (now // 200) % 2 else -50.0, now)
        self.assertEqual(machine.state, State.FOLLOW_UP)

    def test_offline_hold_clears_heard_so_setup_can_fire(self):
        machine, now = answered()
        machine.event(Event.LINK_DOWN, now + 10)
        machine.event(Event.HOLD, now + 500)
        self.assertFalse(machine.heard)

    def test_announcement_gets_no_follow_up(self):
        machine = Machine()
        self.assertFalse(machine.event(Event.REPLY_AUDIO, 0).changed)
        machine.event(Event.ANNOUNCEMENT, 0)
        self.assertEqual(machine.state, State.SPEAKING)
        out = machine.event(Event.REPLY_DONE, 2000)
        self.assertEqual(out.after, State.IDLE)

    def test_offline_wake_shows_a_notice_and_opens_nothing(self):
        machine = Machine()
        machine.event(Event.LINK_DOWN, 0)
        out = machine.event(Event.WAKE, 10)
        self.assertEqual(out.after, State.ERROR)
        self.assertIn(Action.OFFLINE, out.actions)
        self.assertNotIn(Action.OPEN_TURN, out.actions)
        machine.tick(1510)
        self.assertEqual(machine.state, State.IDLE)


if __name__ == "__main__":
    unittest.main()
