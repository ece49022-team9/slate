from dataclasses import dataclass
from enum import IntEnum, IntFlag

import numpy as np

F = np.float32


class State(IntEnum):
    IDLE = 0
    LISTENING = 1
    MUTED = 2
    THINKING = 3
    SPEAKING = 4
    ERROR = 5
    FOLLOW_UP = 6
    APPROVAL = 7
    LIVE = 8


class Event(IntEnum):
    WAKE = 0
    PRESS = 1
    HOLD = 2
    RELEASE = 3
    DOUBLE = 4
    REPLY_AUDIO = 5
    REPLY_DONE = 6
    APPROVAL_OPENED = 7
    APPROVAL_CLOSED = 8
    CANCELLED = 9
    FAILED = 10
    LINK_DOWN = 11
    LINK_UP = 12
    LIVE_STARTED = 13
    LIVE_ENDED = 14
    HINT_DONE = 15
    HINT_PENDING = 16
    EXPECTS_REPLY = 17
    REMOTE_MUTE = 18


class Origin(IntEnum):
    NONE = 0
    WAKE = 1
    BUTTON = 2
    FOLLOW_UP = 3


class Hint(IntEnum):
    NONE = 0
    DONE = 1
    PENDING = 2


class Action(IntFlag):
    NONE = 0
    OPEN_TURN = 1 << 0
    END_TURN = 1 << 1
    CANCEL_TURN = 1 << 2
    STOP_SPEECH = 1 << 3
    APPROVE = 1 << 4
    DECLINE = 1 << 5
    HANG_UP = 1 << 6
    SEND_PREROLL = 1 << 7
    MUTE = 1 << 8
    UNMUTE = 1 << 9
    OFFLINE = 1 << 10
    HINT = 1 << 11
    RELEASE_TAIL = 1 << 12


RESTING = (State.IDLE, State.MUTED, State.APPROVAL)
WAKE_ARMED = (State.IDLE, State.FOLLOW_UP, State.THINKING, State.APPROVAL, State.ERROR)


@dataclass(frozen=True)
class Settings:
    frame_ms: int = 20
    margin_db: float = 10.0
    onset_margin_db: float = 12.0
    onset_floor_db: float = -42.0
    floor_db: float = -58.0
    floor_seed_db: float = -60.0
    speech_ms: int = 120
    burst_ms: int = 40
    onset_ms: int = 160
    fast_silence_ms: int = 300
    base_silence_ms: int = 800
    slow_silence_ms: int = 2000
    no_speech_ms: int = 5000
    max_turn_ms: int = 30000
    held_max_ms: int = 60000
    approve_hold_ms: int = 1000
    follow_ms: int = 5000
    question_follow_ms: int = 8000
    guard_ms: int = 300
    error_ms: int = 1500
    thinking_ms: int = 130000
    speaking_quiet_ms: int = 120000
    live_quiet_ms: int = 60000
    muted_hold_turn: bool = True


@dataclass(frozen=True)
class Output:
    before: State
    after: State
    actions: Action
    origin: Origin

    @property
    def changed(self) -> bool:
        return self.before != self.after


def u32(value: int) -> int:
    return value & 0xFFFFFFFF


def i32(value: int) -> int:
    value &= 0xFFFFFFFF
    return value - (1 << 32) if value >= 1 << 31 else value


class Machine:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or Settings()
        self.state = State.IDLE
        self.origin = Origin.NONE
        self.hint = Hint.NONE
        self.muted = False
        self.online = True
        self.approval = False
        self.heard = False
        self.expects_reply = False
        self.announcement = False
        self.held = False
        self.held_since = 0
        self.burst = 0
        self.entered = 0
        self.deadline = 0
        self.has_deadline = False
        self.speech_run = 0
        self.quiet = 0
        self.onset_run = 0
        self.last_audio = 0
        self.floor = F(self.settings.floor_seed_db)

    @property
    def wake_armed(self) -> bool:
        return not self.muted and self.state in WAKE_ARMED

    def seed_floor(self, floor_db: float) -> None:
        if np.isfinite(floor_db):
            self.floor = F(floor_db)

    def window_ends_ms(self) -> int:
        return self.deadline

    @property
    def uploading(self) -> bool:
        return self.state in (State.LISTENING, State.LIVE)

    def silence_needed(self) -> int:
        if self.held:
            if self.hint == Hint.DONE:
                return self.settings.fast_silence_ms
            return self.settings.slow_silence_ms
        if self.hint == Hint.DONE:
            return self.settings.fast_silence_ms
        if self.hint == Hint.PENDING:
            return self.settings.slow_silence_ms
        return self.settings.base_silence_ms

    def resting(self) -> State:
        if self.muted:
            return State.MUTED
        if self.approval:
            return State.APPROVAL
        return State.IDLE

    def due(self, now: int) -> bool:
        return self.has_deadline and i32(now - self.deadline) >= 0

    def threshold(self, margin: float) -> np.float32:
        relative = F(self.floor + F(margin))
        floor = F(self.settings.floor_db)
        return relative if relative > floor else floor

    def track_floor(self, level: np.float32) -> None:
        level = max(level, F(-100.0))
        if level < self.floor:
            self.floor = F(self.floor + F(F(0.05) * F(level - self.floor)))
        else:
            rate = F(F(0.0002) * F(self.settings.frame_ms))
            self.floor = F(self.floor + F(rate * F(level - self.floor)))

    def stay(self, actions: Action = Action.NONE) -> Output:
        return Output(self.state, self.state, actions, self.origin)

    def go(self, to: State, actions: Action, now: int) -> Output:
        before = self.state
        self.state = to
        self.entered = u32(now)
        self.has_deadline = False
        self.onset_run = 0
        self.burst = 0
        if to not in (State.LISTENING, State.APPROVAL):
            self.held = False
        s = self.settings
        if to == State.FOLLOW_UP:
            window = s.question_follow_ms if self.expects_reply else s.follow_ms
            self.deadline = u32(now + s.guard_ms + window)
            self.has_deadline = True
        elif to == State.ERROR:
            self.deadline = u32(now + s.error_ms)
            self.has_deadline = True
        elif to == State.THINKING:
            self.deadline = u32(now + s.thinking_ms)
            self.has_deadline = True
        elif to == State.SPEAKING:
            self.last_audio = u32(now)
        elif to in RESTING:
            self.origin = Origin.NONE
            self.announcement = False
        return Output(before, to, actions, self.origin)

    def rest(self, actions: Action, now: int) -> Output:
        return self.go(self.resting(), actions, now)

    def open_turn(self, origin: Origin, actions: Action, now: int) -> Output:
        if not self.online:
            return self.go(State.ERROR, actions | Action.OFFLINE, now)
        self.origin = origin
        self.hint = Hint.NONE
        self.heard = origin == Origin.FOLLOW_UP
        self.speech_run = self.settings.speech_ms if self.heard else 0
        self.quiet = 0
        self.expects_reply = False
        self.announcement = False
        self.approval = False
        return self.go(State.LISTENING, actions | Action.OPEN_TURN, now)

    def event(self, event: Event, now: int) -> Output:
        st = self.state
        if event == Event.WAKE:
            if not self.wake_armed:
                return self.stay()
            extra = Action.SEND_PREROLL if st == State.FOLLOW_UP else Action.NONE
            return self.open_turn(Origin.WAKE, extra, now)
        if event == Event.PRESS:
            if st in (State.IDLE, State.MUTED):
                return self.stay(Action.HINT)
            if st in (State.ERROR, State.FOLLOW_UP):
                return self.rest(Action.NONE, now)
            if st in (State.LISTENING, State.THINKING):
                return self.rest(Action.CANCEL_TURN, now)
            if st == State.SPEAKING:
                return self.rest(Action.STOP_SPEECH, now)
            if st == State.APPROVAL:
                self.approval = False
                return self.rest(Action.DECLINE, now)
            if st == State.LIVE:
                return self.rest(Action.HANG_UP, now)
            return self.stay()
        if event == Event.HOLD:
            out = self.stay()
            if st == State.MUTED and not self.settings.muted_hold_turn:
                return self.stay(Action.HINT)
            if st in (State.IDLE, State.ERROR, State.MUTED, State.THINKING):
                out = self.open_turn(Origin.BUTTON, Action.NONE, now)
            elif st == State.FOLLOW_UP:
                out = self.open_turn(Origin.BUTTON, Action.SEND_PREROLL, now)
            elif st == State.SPEAKING:
                out = self.open_turn(Origin.BUTTON, Action.STOP_SPEECH, now)
            elif st == State.LIVE:
                return self.rest(Action.HANG_UP, now)
            if self.state in (State.LISTENING, State.APPROVAL):
                self.held = True
                self.held_since = u32(now)
            return out
        if event == Event.RELEASE:
            if not self.held:
                return self.stay()
            self.held = False
            if st == State.LISTENING:
                if self.heard:
                    return self.go(
                        State.THINKING, Action.END_TURN | Action.RELEASE_TAIL, now
                    )
                return self.rest(Action.CANCEL_TURN, now)
            if st == State.APPROVAL:
                self.approval = False
                return self.rest(Action.DECLINE, now)
            return self.stay()
        if event == Event.DOUBLE:
            actions = Action.NONE
            if st in (State.LISTENING, State.THINKING):
                actions |= Action.CANCEL_TURN
            if st == State.SPEAKING:
                actions |= Action.STOP_SPEECH
            if st == State.LIVE:
                actions |= Action.HANG_UP
            self.muted = not self.muted
            self.held = False
            return self.rest(
                actions | (Action.MUTE if self.muted else Action.UNMUTE), now
            )
        if event == Event.REPLY_AUDIO:
            self.last_audio = u32(now)
            if st in (State.THINKING, State.LISTENING):
                return self.go(State.SPEAKING, Action.NONE, now)
            if st in (
                State.IDLE,
                State.MUTED,
                State.APPROVAL,
                State.FOLLOW_UP,
                State.ERROR,
            ):
                self.origin = Origin.NONE
                self.announcement = True
                return self.go(State.SPEAKING, Action.NONE, now)
            return self.stay()
        if event == Event.REPLY_DONE:
            if st not in (State.SPEAKING, State.THINKING):
                return self.stay()
            if self.approval and not self.muted:
                return self.go(State.APPROVAL, Action.NONE, now)
            if (
                not self.announcement
                and not self.muted
                and self.online
                and self.origin != Origin.NONE
            ):
                return self.go(State.FOLLOW_UP, Action.NONE, now)
            return self.rest(Action.NONE, now)
        if event == Event.APPROVAL_OPENED:
            self.approval = True
            if st in (State.IDLE, State.FOLLOW_UP):
                return self.go(State.APPROVAL, Action.NONE, now)
            return self.stay()
        if event == Event.APPROVAL_CLOSED:
            self.approval = False
            if st == State.APPROVAL:
                return self.rest(Action.NONE, now)
            return self.stay()
        if event == Event.CANCELLED:
            if st in (State.LISTENING, State.THINKING, State.SPEAKING):
                return self.rest(Action.NONE, now)
            return self.stay()
        if event == Event.FAILED:
            if st in (State.MUTED, State.ERROR):
                return self.stay()
            return self.go(State.ERROR, Action.NONE, now)
        if event == Event.LINK_DOWN:
            self.online = False
            if st in (
                State.LISTENING,
                State.THINKING,
                State.SPEAKING,
                State.FOLLOW_UP,
                State.LIVE,
            ):
                return self.go(State.ERROR, Action.OFFLINE, now)
            return self.stay()
        if event == Event.LINK_UP:
            self.online = True
            return self.stay()
        if event == Event.LIVE_STARTED:
            if self.muted or not self.online or st == State.LIVE:
                return self.stay()
            self.quiet = 0
            extra = Action.STOP_SPEECH if st == State.SPEAKING else Action.NONE
            return self.go(State.LIVE, extra, now)
        if event == Event.LIVE_ENDED:
            if st == State.LIVE:
                return self.rest(Action.NONE, now)
            return self.stay()
        if event in (Event.HINT_DONE, Event.HINT_PENDING):
            if st != State.LISTENING:
                return self.stay()
            self.hint = Hint.DONE if event == Event.HINT_DONE else Hint.PENDING
            if self.heard and self.quiet >= self.silence_needed():
                return self.go(State.THINKING, Action.END_TURN, now)
            return self.stay()
        if event == Event.EXPECTS_REPLY:
            self.expects_reply = True
            return self.stay()
        if event == Event.REMOTE_MUTE:
            if self.muted:
                return self.stay()
            self.muted = True
            if st in (State.SPEAKING, State.THINKING):
                return self.stay(Action.MUTE)
            if st == State.LISTENING:
                return self.rest(Action.MUTE | Action.CANCEL_TURN, now)
            if st == State.LIVE:
                return self.rest(Action.MUTE | Action.HANG_UP, now)
            self.held = False
            return self.rest(Action.MUTE, now)
        return self.stay()

    def audio(self, level_db: float, now: int) -> Output:
        level = F(level_db)
        if not np.isfinite(level):
            return self.stay()
        s = self.settings
        if self.state == State.LISTENING:
            if level >= self.threshold(s.margin_db):
                self.burst += s.frame_ms
                self.speech_run += s.frame_ms
                if self.burst >= s.burst_ms:
                    self.quiet = 0
                if self.speech_run >= s.speech_ms:
                    self.heard = True
            else:
                self.burst = 0
                self.quiet += s.frame_ms
                self.track_floor(level)
            if self.heard and self.quiet >= self.silence_needed():
                return self.go(State.THINKING, Action.END_TURN, now)
            return self.stay()
        if self.state == State.LIVE:
            if level >= self.threshold(s.margin_db):
                self.quiet = 0
            else:
                self.quiet += s.frame_ms
                self.track_floor(level)
            if self.quiet >= s.live_quiet_ms:
                return self.rest(Action.HANG_UP, now)
            return self.stay()
        if self.state == State.FOLLOW_UP:
            if i32(now - self.entered) < s.guard_ms:
                return self.stay()
            onset = self.threshold(s.onset_margin_db)
            onset = max(onset, F(s.onset_floor_db))
            if level >= onset:
                self.onset_run += s.frame_ms
                if self.onset_run >= s.onset_ms:
                    return self.open_turn(Origin.FOLLOW_UP, Action.SEND_PREROLL, now)
            else:
                self.onset_run = 0
                self.track_floor(level)
        return self.stay()

    def tick(self, now: int) -> Output:
        s = self.settings
        elapsed = i32(now - self.entered)
        st = self.state
        if st == State.LISTENING:
            if not self.held and not self.heard and elapsed >= s.no_speech_ms:
                return self.rest(Action.CANCEL_TURN, now)
            if elapsed >= (s.held_max_ms if self.held else s.max_turn_ms):
                if self.heard:
                    return self.go(State.THINKING, Action.END_TURN, now)
                return self.rest(Action.CANCEL_TURN, now)
            return self.stay()
        if st == State.THINKING:
            if self.due(now):
                return self.go(State.ERROR, Action.CANCEL_TURN, now)
            return self.stay()
        if st == State.SPEAKING:
            if i32(now - self.last_audio) >= s.speaking_quiet_ms:
                return self.rest(Action.STOP_SPEECH, now)
            return self.stay()
        if st in (State.FOLLOW_UP, State.ERROR):
            if self.due(now):
                return self.rest(Action.NONE, now)
            return self.stay()
        if st == State.APPROVAL:
            if self.held and i32(now - self.held_since) >= s.approve_hold_ms:
                self.approval = False
                self.held = False
                return self.rest(Action.APPROVE, now)
            return self.stay()
        return self.stay()

    def force(self, state: State, now: int) -> Output:
        st = self.state
        if state == State.MUTED:
            self.muted = True
            extra = Action.CANCEL_TURN if self.uploading else Action.NONE
            return self.go(State.MUTED, Action.MUTE | extra, now)
        if state == State.IDLE:
            actions = Action.UNMUTE if self.muted else Action.NONE
            if st in (State.LISTENING, State.THINKING):
                actions |= Action.CANCEL_TURN
            if st == State.SPEAKING:
                actions |= Action.STOP_SPEECH
            if st == State.LIVE:
                actions |= Action.HANG_UP
            self.muted = False
            self.approval = False
            return self.go(State.IDLE, actions, now)
        if state == State.LISTENING:
            if st == State.LISTENING:
                return self.stay()
            extra = Action.STOP_SPEECH if st == State.SPEAKING else Action.NONE
            return self.open_turn(Origin.BUTTON, extra, now)
        if state == State.THINKING:
            if st == State.LISTENING:
                return self.go(State.THINKING, Action.END_TURN, now)
            return self.go(State.THINKING, Action.NONE, now)
        if state in (State.SPEAKING, State.ERROR, State.FOLLOW_UP):
            return self.go(state, Action.NONE, now)
        return self.stay()


class Gesture:
    def __init__(
        self, debounce_ms: int = 30, hold_ms: int = 300, double_ms: int = 400
    ) -> None:
        self.debounce_ms = debounce_ms
        self.hold_ms = hold_ms
        self.double_ms = double_ms
        self.raw = False
        self.stable = False
        self.armed = False
        self.started = False
        self.holding = False
        self.quick_pending = False
        self.changed = 0
        self.down_at = 0
        self.quick_at = 0

    def step(self, pressed: bool, now: int) -> Event | None:
        if not self.started:
            self.started = True
            self.raw = self.stable = pressed
            self.armed = not pressed
            self.changed = now
            return None
        if pressed != self.raw:
            self.raw = pressed
            self.changed = now
        if self.quick_pending and i32(now - self.quick_at) > self.double_ms:
            self.quick_pending = False
        if i32(now - self.changed) >= self.debounce_ms and self.raw != self.stable:
            self.stable = self.raw
            if not self.armed:
                if not self.stable:
                    self.armed = True
                return None
            if self.stable:
                self.down_at = now
                self.holding = False
                return None
            if self.holding:
                self.holding = False
                return Event.RELEASE
            if self.quick_pending:
                self.quick_pending = False
                return Event.DOUBLE
            self.quick_pending = True
            self.quick_at = now
            return Event.PRESS
        if (
            self.armed
            and self.stable
            and not self.holding
            and i32(now - self.down_at) >= self.hold_ms
        ):
            self.holding = True
            self.quick_pending = False
            return Event.HOLD
        return None
