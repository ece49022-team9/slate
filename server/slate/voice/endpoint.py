import re
from dataclasses import dataclass
from typing import Literal

from slate.voice.client import Pause

Hint = Literal["pending", "done"]
WORD = re.compile(r"[a-z0-9]+(?:['-][a-z0-9]+)*")
FILLERS = frozenset(
    {
        "uh",
        "um",
        "uhm",
        "umm",
        "er",
        "erm",
        "ah",
        "eh",
        "hm",
        "hmm",
        "mm",
        "mmm",
        "mhm",
        "mm-hmm",
        "uh-huh",
        "huh",
        "oh",
        "okay",
        "ok",
    }
)
DANGLING = frozenset(
    {
        "uh",
        "um",
        "uhm",
        "umm",
        "er",
        "erm",
        "and",
        "or",
        "but",
        "so",
        "because",
        "cause",
        "if",
        "then",
        "than",
        "like",
        "the",
        "a",
        "an",
        "my",
        "your",
        "our",
        "their",
        "his",
        "her",
        "its",
        "this",
        "that",
        "these",
        "those",
        "to",
        "of",
        "for",
        "with",
        "at",
        "in",
        "on",
        "from",
        "by",
        "about",
        "into",
        "onto",
        "as",
        "is",
        "are",
        "was",
        "be",
        "plus",
        "minus",
        "times",
        "point",
    }
)
NUMBERS = frozenset(
    {
        "zero",
        "one",
        "two",
        "three",
        "four",
        "five",
        "six",
        "seven",
        "eight",
        "nine",
        "ten",
        "eleven",
        "twelve",
        "thirteen",
        "fourteen",
        "fifteen",
        "sixteen",
        "seventeen",
        "eighteen",
        "nineteen",
        "twenty",
        "thirty",
        "forty",
        "fifty",
        "sixty",
        "seventy",
        "eighty",
        "ninety",
        "hundred",
        "thousand",
        "million",
    }
)
HESITATIONS = FILLERS - {"okay", "ok", "oh", "huh"}
OPEN_ENDS = (",", ";", ":", "-", "...", "…")


@dataclass(frozen=True)
class EndpointSettings:
    head: int = 2
    done_at: float = 0.5
    resume_below: float = 0.3
    done_steps: int = 2
    warmup_steps: int = 12


def words(text: str) -> list[str]:
    return WORD.findall(text.lower())


def dangling(text: str) -> bool:
    text = text.rstrip()
    found = words(text)
    if not found:
        return False
    last = found[-1]
    if last in HESITATIONS:
        return True
    if text.endswith(OPEN_ENDS):
        return True
    if text[-1] in ".?!":
        return False
    return last in DANGLING or last in NUMBERS or any(c.isdigit() for c in last)


def only_filler(text: str) -> bool:
    return all(word in FILLERS for word in words(text))


class Endpoint:
    def __init__(self, settings: EndpointSettings | None = None) -> None:
        self.settings = settings or EndpointSettings()
        self.text = ""
        self.chance: float | None = None
        self.above = 0
        self.state: Hint | None = None

    def heard(self, piece: str) -> Hint | None:
        self.text += piece
        return self.decide()

    def paused(self, pause: Pause) -> Hint | None:
        if pause.step < self.settings.warmup_steps:
            return None
        if self.settings.head >= len(pause.heads):
            raise ValueError(
                f"slate.endpoint: head {self.settings.head} is missing from "
                f"{len(pause.heads)} pause heads"
            )
        self.chance = pause.heads[self.settings.head]
        self.above = self.above + 1 if self.chance >= self.settings.done_at else 0
        return self.decide()

    def wanted(self) -> Hint:
        if dangling(self.text):
            return "pending"
        if self.state == "done":
            return "pending" if self.chance < self.settings.resume_below else "done"
        if self.above >= self.settings.done_steps:
            return "done"
        return "pending"

    def decide(self) -> Hint | None:
        if self.chance is None or not words(self.text):
            return None
        wanted = self.wanted()
        if wanted == self.state:
            return None
        self.state = wanted
        return wanted
