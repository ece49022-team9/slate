import html
import logging
import os
import re
import unicodedata
from typing import Literal

logger = logging.getLogger("slate.plain_text")

Mode = Literal["speech", "display"]

TARGET = r"\((?:[^()\s]|\([^()\s]*\))*(?:\s+\"[^\"]*\")?\)"
LINK = r"\[([^\[\]]*)\]" + TARGET
URL = r"(?:https?://|www\.)[^\s<>()\[\]]*(?:\([^\s()]*\)[^\s<>()\[\]]*)*"
CITATION_LEAD = r"(?:(?:sources?|see|via|from|cf\.?)\s*:?\s*)?"
CITATION = re.compile(
    r"\s*(?<!\])\(\s*"
    + CITATION_LEAD
    + rf"(?:{LINK}|{URL})(?:\s*(?:[,;]|and)?\s*(?:{LINK}|{URL}))*"
    + r"\s*\)",
    re.IGNORECASE,
)
IMAGE = re.compile(r"!" + LINK)
LINK_PATTERN = re.compile(LINK)
URL_PATTERN = re.compile(URL, re.IGNORECASE)
URL_TAIL = ".,;:!?'\"”’"
DOMAIN = re.compile(
    r"(?:https?://)?(?:www\.)?((?:[\w-]+\.)+[a-z]{2,})(?:[/?#]\S*)?", re.IGNORECASE
)
FOOTNOTE = re.compile(r"\[\^?\d{1,3}\]|【[^】]*】|\[\d{1,3}(?:[,\s]+\d{1,3})*\](?!\()")
TAG = re.compile(r"</?[a-zA-Z][^<>]*>")
BREAK = re.compile(r"<br\s*/?>", re.IGNORECASE)
EMOJI = re.compile("[\U0001f000-\U0001faff☀-➿⬀-⯿⌀-⏿︎️‍⃣\U000e0020-\U000e007f]")
FENCE = re.compile(r"\s*(```|~~~)")
RULE = re.compile(r"\s*([-*_])(?:\s*\1){2,}\s*")
HEADING = re.compile(r"\s*#{1,6}\s+")
QUOTE = re.compile(r"\s*(?:>\s?)+")
BULLET = re.compile(r"(\s*)([-*+•▪◦‣])\s+(?:\[[ xX]\]\s+)?")
NUMBER = re.compile(r"(\s*)(\d{1,3})([.)])\s+")
TABLE_SEPARATOR = re.compile(r":?-{2,}:?")
SPOKEN_ENDING = re.compile(r"[\w)\]\"'’”%]$")
ASCII = {
    "‘": "'",
    "’": "'",
    "‚": "'",
    "“": '"',
    "”": '"',
    "„": '"',
    "–": "-",
    "—": "-",
    "‒": "-",
    "−": "-",
    "…": "...",
    "•": "-",
    "·": "-",
    "×": "x",
    "÷": "/",
    "°": " deg",
    " ": " ",
    " ": " ",
    " ": " ",
}
HOLD_LIMIT = 400


def site(url: str) -> str:
    match = DOMAIN.fullmatch(url.strip())
    if match is None:
        return ""
    return match.group(1).lower()


def domain_like(label: str) -> bool:
    label = label.strip().strip("`*_")
    return bool(DOMAIN.fullmatch(label))


def split_url(match: re.Match) -> tuple[str, str]:
    url = match.group(0)
    tail = ""
    while url and url[-1] in URL_TAIL:
        tail = url[-1] + tail
        url = url[:-1]
    return url, tail


class Cleaner:
    def __init__(self, mode: Mode) -> None:
        self.mode = mode
        self.sites: list[str] = []

    def remember(self, url: str) -> None:
        name = site(url)
        if name and name not in self.sites:
            self.sites.append(name)

    def citation(self, match: re.Match) -> str:
        for url in re.findall(r"\(([^()\s]+)", match.group(0)):
            self.remember(url)
        for url in URL_PATTERN.findall(match.group(0)):
            self.remember(url)
        return "\x00"

    def link(self, match: re.Match) -> str:
        label = match.group(1).strip()
        parts = match.group(0)[len(match.group(1)) + 3 : -1].split()
        target = parts[0] if parts else ""
        self.remember(target)
        if not label or label.isdigit():
            return ""
        if domain_like(label):
            return site(label) or site(target)
        return label

    def bare_url(self, match: re.Match) -> str:
        url, tail = split_url(match)
        self.remember(url)
        return site(url) + tail

    def inline(self, line: str) -> str:
        line = BREAK.sub(" ", line)
        line = html.unescape(line)
        line = TAG.sub("", line)
        line = IMAGE.sub("", line)
        line = CITATION.sub(self.citation, line)
        line = LINK_PATTERN.sub(self.link, line)
        line = URL_PATTERN.sub(self.bare_url, line)
        line = FOOTNOTE.sub("", line)
        line = EMOJI.sub("", line)
        line = line.replace("~~", "").replace("`", "")
        line = re.sub(r"(?<!\w)_+(?=\S)|(?<=\S)_+(?!\w)", "", line)
        if self.mode == "speech":
            line = self.speakable(line)
        else:
            line = re.sub(r"(?<!\d)\*+|\*+(?!\d)", "", line)
        line = re.sub(r"([.!?])\s*\x00\s*[.,;:]?", r"\1", line)
        line = line.replace("\x00", "")
        line = re.sub(r"\(\s*\)|\[\s*\]", "", line)
        line = re.sub(r"[ \t]+", " ", line)
        line = re.sub(r" +([.,;:!?)\]])", r"\1", line)
        line = re.sub(r"([(\[]) +", r"\1", line)
        line = re.sub(r"^[,;:.](?=\s|$)\s*", "", line)
        return line

    def speakable(self, line: str) -> str:
        line = re.sub(r"(?<=\d) *\* *(?=\d)", " times ", line)
        line = line.replace("*", "")
        line = re.sub(r"(?<=\d) *[–—] *(?=\d)", " to ", line)
        line = re.sub(r" *(?:→|->|=>|⟶|➔) *", " to ", line)
        line = re.sub(r"[←⇐]|<-", "", line)
        line = re.sub(r"~(?=\s*\d)", "about ", line)
        line = re.sub(r"#(?=\d)", "number ", line)
        line = re.sub(r"\s*&\s*", " and ", line)
        line = re.sub(r"\s*[|•·▪◦‣]\s*", ", ", line)
        line = re.sub(r"[#\\^{}\[\]]", "", line)
        return line

    def table_row(self, line: str) -> str | None:
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if all(TABLE_SEPARATOR.fullmatch(cell) or not cell for cell in cells):
            return None
        cells = [self.inline(cell) for cell in cells]
        joined = (", " if self.mode == "speech" else " | ").join(
            cell for cell in cells if cell
        )
        return joined

    def line(self, line: str, complete: bool, code: bool) -> str | None:
        if code:
            return None if self.mode == "speech" else line.rstrip()
        if self.mode == "speech" and complete and RULE.fullmatch(line):
            return None
        if self.mode == "display" and complete and RULE.fullmatch(line):
            return "---"
        if line.lstrip().startswith("|"):
            text = self.table_row(line)
        else:
            prefix = ""
            body = line
            if heading := HEADING.match(body):
                body = body[heading.end() :]
            elif quote := QUOTE.match(body):
                body = body[quote.end() :]
            if bullet := BULLET.match(body):
                body = body[bullet.end() :]
                prefix = bullet.group(1) + "- "
            elif number := NUMBER.match(body):
                body = body[number.end() :]
                prefix = number.group(1) + number.group(2) + ". "
            text = self.inline(body).strip()
            if text and self.mode == "display":
                text = prefix.replace("\t", "  ") + text
        if not text:
            return None
        if self.mode == "speech" and complete and SPOKEN_ENDING.search(text):
            text += "."
        return text

    def clean(self, text: str, final: bool) -> str:
        lines = text.split("\n")
        output: list[str] = []
        code = False
        blank = False
        for index, raw in enumerate(lines):
            complete = final or index < len(lines) - 1
            if FENCE.match(raw):
                code = not code
                continue
            cleaned = self.line(raw, complete, code)
            if cleaned is None:
                blank = blank or (not raw.strip() and bool(output))
                continue
            if blank and self.mode == "display":
                output.append("")
            blank = False
            output.append(cleaned)
        return "\n".join(output).rstrip()


def unmatched_opener(text: str) -> int | None:
    openers: list[int] = []
    for index, character in enumerate(text):
        if character in "([":
            openers.append(index)
        elif character in ")]" and openers:
            openers.pop()
    recent = [index for index in openers if len(text) - index <= HOLD_LIMIT]
    return recent[0] if recent else None


def settled(text: str, final: bool) -> int:
    if final:
        return len(text)
    end = max(text.rfind(" "), text.rfind("\n"), text.rfind("\t")) + 1
    line_start = text.rfind("\n") + 1
    last_line = text[line_start:].lstrip()
    if end > line_start and (
        last_line.startswith("|") or re.match(r"[-*_]{3}", last_line)
    ):
        end = line_start
    opener = unmatched_opener(text[:end])
    if opener is not None:
        end = opener - 1 if opener and text[opener - 1] == "!" else opener
    return end


def for_speech(text: str, final: bool = True) -> str:
    cleaner = Cleaner("speech")
    spoken = cleaner.clean(text[: settled(text, final)], final=final)
    if final and not re.search(r"\w", spoken) and cleaner.sites:
        return " and ".join(cleaner.sites) + "."
    return spoken


def for_display(text: str, final: bool = True) -> str:
    cleaner = Cleaner("display")
    shown = cleaner.clean(text[: settled(text, final)], final=final)
    if final and not re.search(r"\w", shown) and cleaner.sites:
        return "\n".join(cleaner.sites)
    return shown


def for_screen(text: str) -> str:
    shown = for_display(text)
    folded = "".join(ASCII.get(character, character) for character in shown)
    folded = re.sub(r"\s+", " ", unicodedata.normalize("NFKD", folded))
    return "".join(
        character for character in folded if "\x20" <= character <= "\x7e"
    ).strip()


class SpeechStream:
    def __init__(self) -> None:
        self.raw = ""
        self.sent = ""

    def feed(self, text: str, *, final: bool = False) -> str:
        self.raw += text
        spoken = for_speech(self.raw, final)
        if not spoken.startswith(self.sent):
            shared = len(os.path.commonprefix([self.sent, spoken]))
            logger.warning(
                "Spoken text changed after it was sent: sent %r, now %r",
                self.sent[shared:],
                spoken[shared:],
            )
        fresh = spoken[len(self.sent) :]
        if len(spoken) > len(self.sent):
            self.sent = spoken
        return fresh
