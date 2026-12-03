import re

from slate.voice.endpoint import FILLERS, words

CLOSERS = frozenset(
    {
        "thanks",
        "thank you",
        "thanks slate",
        "thank you slate",
        "thank you so much",
        "thanks a lot",
        "no thanks",
        "no thank you",
        "cool thanks",
        "great thanks",
        "perfect thanks",
        "awesome thanks",
        "got it",
        "got it thanks",
        "that's all",
        "thats all",
        "that's all thanks",
        "that's it",
        "thats it",
        "no that's it",
        "no that's all",
        "never mind",
        "nevermind",
        "all good",
        "sounds good",
        "that's great",
        "that's perfect",
        "perfect",
        "great",
        "cool",
        "awesome",
        "nice",
    }
)
OPENERS = frozenset(
    {
        "yes",
        "yeah",
        "yep",
        "no",
        "nope",
        "so",
        "well",
        "thanks",
        "please",
        "actually",
        "sorry",
        "wait",
        "hey",
        "hi",
        "hello",
        "also",
        "and",
        "but",
        "now",
        "then",
        "great",
        "cool",
        "alright",
        "right",
        "sure",
        "okay",
        "ok",
        "oh",
        "um",
        "uh",
        "slate",
        "perfect",
        "fine",
        "good",
        "nice",
        "hmm",
        "first",
        "second",
        "next",
        "today",
        "tomorrow",
        "tonight",
        "again",
        "honestly",
        "seriously",
        "really",
        "anyway",
        "besides",
        "otherwise",
        "instead",
        "maybe",
        "probably",
        "definitely",
        "absolutely",
        "wow",
        "interesting",
        "huh",
        "oops",
        "excellent",
        "awesome",
        "lovely",
        "fantastic",
        "true",
        "correct",
        "exactly",
        "wrong",
        "nah",
        "plus",
        "finally",
        "lastly",
        "meanwhile",
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
        "here",
        "there",
        "look",
        "listen",
        "quick",
        "question",
    }
)
ENDEARMENTS = (
    r"honey|babe|baby|sweetie|sweetheart|darling|dear|mom|mum|mommy|dad|daddy|"
    r"guys|buddy|dude|kids|bro|man"
)
CALLED = re.compile(r"^\s*(?:(?i:hey|hi|yo|oh)\s+)?([A-Z][a-z]+),")
GREETED = re.compile(r"^\s*(?i:hey|hi|yo)\s+([A-Z][a-z]+)\b")
DEAR = re.compile(rf"^\s*(?:(?:hey|hi|yo|oh)\s+)?(?:{ENDEARMENTS})\b[,!?]", re.I)
ABOUT = re.compile(
    r"\b(?:ask|asked|tell|told|did|does|let)\s+slate\b"
    r"|\bslate\s+(?:just\s+)?(?:said|says|thinks|told|answered|heard)\b"
)


def content(text: str) -> list[str]:
    return [word for word in words(text) if word not in FILLERS]


def elsewhere(text: str, asked: bool = False) -> str | None:
    found = content(text)
    if len(found) < (1 if asked else 2):
        return f"{len(found)} word{'' if len(found) == 1 else 's'} after the filler"
    if " ".join(found) in CLOSERS:
        return "a closing remark that needs no answer"
    for pattern in (CALLED, GREETED):
        name = pattern.match(text)
        if name and name.group(1).lower() not in OPENERS:
            return f"it calls someone else ({name.group(1)})"
    if DEAR.match(text):
        return "it calls someone else"
    if ABOUT.search(" ".join(words(text))):
        return "it talks about Slate, not to it"
    return None
