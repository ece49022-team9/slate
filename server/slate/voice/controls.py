import re
from dataclasses import dataclass

DEFAULT_VOLUME = 100
QUIETEST = 10
STEP = 20
SMALL_STEP = 10
BIG_STEP = 40
UNITS = {
    "zero": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
}
TENS = {
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}
LEADS = re.compile(
    r"^(?:(?:hey|ok|okay|so|um|uh|alright|all right|please|slate|"
    r"can you|could you|would you|will you|can we|could we|i want you to|"
    r"i'd like you to|i need you to)\s+)+"
)
TAILS = re.compile(
    r"(?:\s+(?:please|thanks|thank you|now|slate|for me|right now|okay|ok))+$"
)
AMOUNT = (
    r"(?:\s+(?P<amount>a bit|a little bit|a little|a tad|slightly|a lot|way more|"
    r"a bunch|some|more|even more))?"
)
BEFORE = r"(?:(?P<before>a bit|a little bit|a little|a tad|slightly|a lot|much|way) )?"
NUMBER = r"(?P<number>[a-z0-9 -]+?)"
THING = r"(?:it|that|the volume|volume|the sound|the speaker|your voice|yourself|you)"
DOWN = [
    rf"(?:turn|bring|put|dial|take) {THING} down{AMOUNT}",
    rf"(?:turn|bring|dial) down (?:the volume|the sound|your voice|the speaker)"
    rf"{AMOUNT}",
    rf"(?:lower|reduce|decrease) (?:the volume|the sound|your voice|your volume)"
    rf"{AMOUNT}",
    rf"volume down{AMOUNT}",
    rf"(?:be |speak |talk )?{BEFORE}(?:quieter|softer|more quietly|more softly)"
    rf"{AMOUNT}",
    r"(?:you're|you are|that's|that is|it's|it is|this is) (?:way |much )?too loud",
    r"too loud",
    r"not so loud",
]
UP = [
    rf"(?:turn|bring|put|dial|crank) {THING} up{AMOUNT}",
    rf"(?:turn|bring|dial|crank) up (?:the volume|the sound|your voice|the speaker)"
    rf"{AMOUNT}",
    rf"(?:raise|increase|boost) (?:the volume|the sound|your voice|your volume)"
    rf"{AMOUNT}",
    rf"volume up{AMOUNT}",
    rf"(?:be |speak |talk )?{BEFORE}louder{AMOUNT}",
    r"speak up",
    r"(?:you're|you are|that's|that is|it's|it is|this is) (?:way |much )?too quiet",
    r"too quiet",
    r"i can't hear you",
    r"i cannot hear you",
]
SET = [
    rf"(?:set|change|put|turn|make|adjust) (?:the |your )?volume (?:to|at) {NUMBER}",
    rf"(?:set|turn|put) (?:it|yourself|the sound|the speaker) to {NUMBER} percent",
    rf"volume (?:to |at )?{NUMBER}",
    rf"{NUMBER} percent volume",
]
LOUDEST = [
    r"(?:set |turn |put )?(?:the )?volume (?:to |at )?(?:max|maximum|full|the max|"
    r"100 percent|a hundred percent)",
    r"(?:max|maximum|full) volume",
    r"(?:turn|crank) it all the way up",
]
HALF = [r"(?:set |turn |put )?(?:the )?volume (?:to |at )?half", r"half volume"]
MUTE = [
    r"stop listening(?: to me| to us| for now)?",
    r"mute(?: yourself| your mic| your microphone| the mic| the microphone)?",
    r"turn off (?:the|your) (?:mic|microphone)",
    r"turn (?:the|your) (?:mic|microphone) off",
    r"go (?:on|to) mute",
]
UNMUTE = [
    r"unmute(?: yourself| your mic| your microphone| the mic| the microphone)?",
    r"turn on (?:the|your) (?:mic|microphone)",
    r"turn (?:the|your) (?:mic|microphone) on",
    r"start listening(?: again)?",
]


@dataclass(frozen=True)
class Control:
    kind: str
    said: str
    volume: int | None = None
    mute: bool = False

    def fields(self) -> dict:
        found: dict = {}
        if self.volume is not None:
            found["volume"] = self.volume
        if self.mute:
            found["mute"] = True
        return found


def normalized(text: str) -> str:
    text = text.lower().replace("%", " percent").replace("’", "'")
    text = re.sub(r"[^a-z0-9' -]+", " ", text)
    text = " ".join(text.replace("-", " ").split())
    previous = None
    while previous != text:
        previous = text
        text = LEADS.sub("", text)
        text = TAILS.sub("", text).strip()
    return text


def number(words: str) -> int | None:
    words = words.strip().removesuffix(" percent").strip()
    if re.fullmatch(r"\d{1,3}", words):
        return int(words)
    total = 0
    parts = words.replace(" and ", " ").split()
    if not parts:
        return None
    if parts in (["a", "hundred"], ["one", "hundred"], ["hundred"]):
        return 100
    for part in parts:
        if part in TENS and total == 0:
            total = TENS[part]
        elif part in UNITS and (total == 0 or (total % 10 == 0 and UNITS[part] < 10)):
            total += UNITS[part]
        else:
            return None
    return total


def step(found: re.Match) -> int:
    fields = found.groupdict()
    amount = fields.get("amount") or fields.get("before")
    if amount in ("a bit", "a little bit", "a little", "a tad", "slightly"):
        return SMALL_STEP
    if amount in ("a lot", "way more", "a bunch", "much", "way"):
        return BIG_STEP
    return STEP


def matched(patterns: list[str], text: str) -> re.Match | None:
    for pattern in patterns:
        if found := re.fullmatch(pattern, text):
            return found
    return None


def control(text: str, volume: int, muted: bool) -> Control | None:
    said = normalized(text)
    if not said:
        return None
    if matched(MUTE, said):
        return Control(
            "mute",
            "Okay, I'll stop listening. Press the button twice to unmute me.",
            mute=True,
        )
    if matched(UNMUTE, said):
        if muted:
            return Control("unmute", "Only my button can unmute me: press it twice.")
        return Control("unmute", "I'm already listening.")
    if matched(LOUDEST, said):
        return absolute(100, volume)
    if matched(HALF, said):
        return absolute(50, volume)
    if found := matched(DOWN, said):
        return relative(volume, -step(found))
    if found := matched(UP, said):
        return relative(volume, step(found))
    if found := matched(SET, said):
        value = number(found.group("number"))
        if value is None or value > 100:
            return None
        return absolute(value, volume)
    return None


def absolute(value: int, volume: int) -> Control:
    target = max(QUIETEST, min(100, value))
    if target != value:
        said = f"The lowest I go is {QUIETEST} percent, so I set it to that."
    elif target == volume:
        said = f"The volume is already {target} percent."
    else:
        said = f"Volume set to {target} percent."
    return Control("volume", said, volume=target)


def relative(volume: int, change: int) -> Control:
    target = max(QUIETEST, min(100, volume + change))
    if target == volume:
        said = (
            "I'm already at full volume."
            if change > 0
            else f"I'm already as quiet as I go, {QUIETEST} percent."
        )
        return Control("volume", said, volume=target)
    word = "up" if change > 0 else "down"
    return Control("volume", f"Turned it {word} to {target} percent.", volume=target)
