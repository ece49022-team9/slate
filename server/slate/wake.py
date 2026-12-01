import math
from dataclasses import dataclass, field
from enum import Enum

FEATURES = 40
HOP_SAMPLES = 160
MAX_WINDOW = 16


def quantize(feature: int) -> int:
    value = (int(feature) * 256 + 333) // 666 - 128
    return max(-128, min(127, value))


def level_db(samples) -> float:
    if len(samples) == 0:
        return -120.0
    energy = sum(float(s) * float(s) for s in samples)
    rms = math.sqrt(energy / len(samples)) / 32768.0
    if rms < 1e-6:
        return -120.0
    return 20.0 * math.log10(rms)


@dataclass(frozen=True)
class WakeSettings:
    cutoff: int = 242
    window: int = 4
    warmup: int = 100


@dataclass
class WakeDetector:
    settings: WakeSettings = field(default_factory=WakeSettings)
    recent: list[int] = field(default_factory=list)
    index: int = 0
    ignore: int = 0

    def __post_init__(self) -> None:
        window = max(1, min(MAX_WINDOW, self.settings.window))
        self.settings = WakeSettings(self.settings.cutoff, window, self.settings.warmup)
        self.reset()

    def reset(self) -> None:
        self.recent = [0] * self.settings.window
        self.index = 0
        self.ignore = -self.settings.warmup

    def clear_window(self) -> None:
        self.disarm(False)

    def disarm(self, speaking: bool) -> None:
        self.recent = [0] * self.settings.window
        self.index = 0
        if speaking:
            guard = -min(self.settings.warmup, 25)
            if self.ignore > guard:
                self.ignore = guard
        elif self.ignore < 0:
            self.ignore += 1

    def step(self, inferred: bool, probability: int) -> bool:
        if inferred:
            self.index = (self.index + 1) % self.settings.window
            self.recent[self.index] = probability
        if self.recent[self.index] < self.settings.cutoff and self.ignore < 0:
            self.ignore += 1
        if self.ignore < 0:
            return False
        if sum(self.recent) <= self.settings.cutoff * self.settings.window:
            return False
        self.reset()
        return True

    def average(self) -> int:
        return sum(self.recent) // self.settings.window


class EndpointAction(Enum):
    WAIT = 0
    FINISH = 1
    ABANDON = 2


@dataclass(frozen=True)
class EndpointSettings:
    margin_db: float = 11.5
    floor_db: float = -58.0
    grace_frames: int = 25
    speech_frames: int = 18
    silence_frames: int = 90
    start_frames: int = 600
    max_frames: int = 2000


@dataclass
class Endpointer:
    settings: EndpointSettings = field(default_factory=EndpointSettings)
    threshold_db: float = -58.0
    frames: int = 0
    speech: int = 0
    quiet: int = 0
    active: bool = False

    def start(self, noise_db: float) -> None:
        self.threshold_db = max(
            noise_db + self.settings.margin_db, self.settings.floor_db
        )
        self.frames = 0
        self.speech = 0
        self.quiet = 0
        self.active = True

    def step(self, level: float) -> EndpointAction:
        if not self.active:
            return EndpointAction.WAIT
        self.frames += 1
        if self.frames > self.settings.grace_frames:
            if level >= self.threshold_db:
                self.speech += 1
                self.quiet = 0
            else:
                self.quiet += 1
        action = EndpointAction.WAIT
        heard = self.speech >= self.settings.speech_frames
        if heard and self.quiet >= self.settings.silence_frames:
            action = EndpointAction.FINISH
        elif not heard and self.frames >= self.settings.start_frames:
            action = EndpointAction.ABANDON
        elif self.frames >= self.settings.max_frames:
            action = EndpointAction.FINISH
        if action is not EndpointAction.WAIT:
            self.active = False
        return action


class EnergyState(Enum):
    QUIET = 0
    WAKE = 1
    ACTIVE = 2


@dataclass(frozen=True)
class EnergyGateSettings:
    margin_db: float = 12.0
    floor_db: float = -64.0
    hangover_frames: int = 180
    warmup_frames: int = 150


@dataclass
class EnergyGate:
    settings: EnergyGateSettings = field(default_factory=EnergyGateSettings)
    warmup: int = 0
    hangover: int = 0
    sleeping: bool = False

    def __post_init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.warmup = self.settings.warmup_frames
        self.hangover = 0
        self.sleeping = False

    def step(self, level: float, noise: float) -> EnergyState:
        threshold = max(noise + self.settings.margin_db, self.settings.floor_db)
        loud = level >= threshold
        if self.warmup > 0:
            self.warmup -= 1
            if loud:
                self.hangover = self.settings.hangover_frames
            elif self.hangover > 0:
                self.hangover -= 1
            self.sleeping = False
            return EnergyState.ACTIVE
        if loud:
            waking = self.sleeping
            self.sleeping = False
            self.hangover = self.settings.hangover_frames
            return EnergyState.WAKE if waking else EnergyState.ACTIVE
        if self.hangover > 0:
            self.hangover -= 1
            self.sleeping = False
            return EnergyState.ACTIVE
        self.sleeping = True
        return EnergyState.QUIET
