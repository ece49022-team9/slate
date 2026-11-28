import re
from typing import Literal

Mode = Literal["speech", "display"]
HOLD_LIMIT = 300
TARGET = r"(?:[^()\s]*(?:\([^()\s]*\)[^()\s]*)*)(?:\s+\"[^\"\n]*\")?"
LINK = re.compile(r"\[([^\[\]\n]{0,300})\]\((" + TARGET + r")\)")
IMAGE = re.compile(r"!\[[^\[\]\n]{0,300}\]\(" + TARGET + r"\)")
URL = re.compile(
    r"(?:https?://|www\.)[^\s<>()\[\]]*(?:\([^\s()]*\)[^\s<>()\[\]]*)*", re.IGNORECASE
)
URL_TAIL = ".,;:!?'\"”’"
DOMAIN = re.compile(
    r"(?:https?://)?(?:www\.)?((?:[\w-]+\.)+[a-z]{2,})(?:[/?#]\S*)?", re.IGNORECASE
)
SEPARATOR = r"[\s,;:]|and\b|or\b|via\b|see\b|sources?\b|from\b"
MARK = r"\x00|\x01[^\x01\x02\n]*\x02"
GROUP = re.compile(
    rf" ?[(\[](?:{SEPARATOR})*(?:{MARK})(?:{SEPARATOR}|{MARK})*[)\]]", re.IGNORECASE
)
MARKED = re.compile(r"\x01([^\x01\x02\n]*)\x02")
FOOTNOTE = re.compile(r"\[\^\d{1,3}\]|【[^】\n]{0,80}】")
BLOCK_TAGS = "br|p|div|li|tr|td|th|hr|ul|ol|h[1-6]|blockquote|table"
INLINE_TAGS = "b|i|u|s|em|strong|small|mark|del|ins|sub|sup|code|pre|span"
TAG = re.compile(
    rf"</?(?:{BLOCK_TAGS}|{INLINE_TAGS})>|<br\s*/>|<a\s+href=\"[^\"<>\n]*\">|</a>",
    re.IGNORECASE,
)
BLOCK_TAG = re.compile(rf"</?(?:{BLOCK_TAGS})>|<br\s*/>", re.IGNORECASE)
ENTITIES = {
    "&amp;": "&",
    "&lt;": "<",
    "&gt;": ">",
    "&quot;": '"',
    "&#39;": "'",
    "&apos;": "'",
    "&nbsp;": " ",
}
ENTITY = re.compile("|".join(ENTITIES))
EMOJI = re.compile("[\U0001f000-\U0001faff☀-➿⬀-⯿⌀-⏿︎️‍⃣\U000e0020-\U000e007f]")
STRONG = re.compile(
    r"(?<![\w*\\])(\*{1,3})(?=[^\s*])([^\n]{1,300}?)(?<=[^\s*])\1(?![\w*])"
)
UNDER = re.compile(r"(?<![\w_])(_{1,2})(?=[^\s_])([^\n]{1,300}?)(?<=[^\s_])\1(?![\w_])")
STRIKE = re.compile(r"~~(?=\S)([^\n]{1,300}?)(?<=\S)~~")
CODE_SPAN = re.compile(r"`([^`\n]{1,300})`")
EMPHASIS = {"*": STRONG, "_": UNDER, "~": STRIKE}
OPENER = re.compile(
    r"(?<![\w*\\])\*{1,3}(?=[^\s*])|(?<![\w_])_{1,2}(?=[^\s_])|~~(?=\S)"
)
LINK_START = re.compile(
    r"!?\[|\((?=\s*(?:(?:sources?|see|via|from)\b:?\s*)?(?:\[|https?://|www\.|$))",
    re.IGNORECASE,
)
FENCE = re.compile(r"\s*(```|~~~)")
RULE = re.compile(r"\s*([-*_])(?:\s*\1){2,}\s*")
RULE_START = re.compile(r"\s*([-*_])\s*\1\s*\1")
HEADING = re.compile(r"\s*#{1,6}\s+")
QUOTE = re.compile(r"\s*(?:>\s?)+")
BULLET = re.compile(r"(\s*)[-*+•]\s+")
TASK_BOX = re.compile(r"\s*\[[ xX]\](?:\s+|$)")
NUMBER = re.compile(r"(\s*)(\d{1,3})[.)]\s+")
TABLE_SEPARATOR = re.compile(r":?-{2,}:?")
CLOSING = re.compile(r"$|[,;:!?)\]]|\.(?!\w)")
SPOKEN_ENDING = re.compile(r"[\w)\]\"'’”%]$")
SPACE_BEFORE_PUNCTUATION = re.compile(r" +([.,;:!?])(?=\s|$|[.,;:!?)\]])")
SCREEN_ASCII = str.maketrans(
    {
        **dict.fromkeys("‘’‚‛", "'"),
        **dict.fromkeys("“”„", '"'),
        **dict.fromkeys("–—‒―", "-"),
        **dict.fromkeys("\u00a0\u2009\u202f", " "),
        "…": "...",
    }
)
MARKERS = str.maketrans("", "", "\x00\x01\x02\x03")


def site(url: str) -> str:
    match = DOMAIN.fullmatch(url.strip())
    return match.group(1).lower() if match else ""


def split_url(url: str) -> tuple[str, str]:
    tail = ""
    while url and url[-1] in URL_TAIL:
        tail = url[-1] + tail
        url = url[:-1]
    return url, tail


def underline(match: re.Match) -> str:
    return match.group(2) if " " in match.group(2) else match.group(0)


def unwrap_emphasis(text: str) -> str:
    text = STRIKE.sub(r"\1", text)
    text = STRONG.sub(r"\2", text)
    return UNDER.sub(underline, text)


def closes(segment: str, start: int) -> bool:
    return bool(EMPHASIS[segment[start]].match(segment, start))


def close_paren(segment: str, start: int) -> int | None:
    depth = 0
    for index in range(start, min(len(segment), start + HOLD_LIMIT)):
        if segment[index] == "(":
            depth += 1
        elif segment[index] == ")":
            depth -= 1
            if depth == 0:
                return index
    return None


def link_open(segment: str, start: int) -> bool:
    bracket = start + 1 if segment[start] == "!" else start
    if segment[bracket] == "(":
        return close_paren(segment, bracket) is None
    end = segment.find("]", bracket, bracket + HOLD_LIMIT)
    if end < 0 or end + 1 == len(segment):
        return True
    if segment[end + 1] != "(":
        return False
    return not LINK.match(segment, bracket)


def hold_from(segment: str) -> int | None:
    spans = [match.span() for links in (LINK, URL) for match in links.finditer(segment)]
    holds = [
        match.start()
        for match in LINK_START.finditer(segment)
        if len(segment) - match.start() <= HOLD_LIMIT
        and link_open(segment, match.start())
    ]
    holds += [
        match.start()
        for match in OPENER.finditer(segment)
        if len(segment) - match.start() <= HOLD_LIMIT
        and not closes(segment, match.start())
        and not any(start < match.start() < end for start, end in spans)
    ]
    return min(holds) if holds else None


class PlainStream:
    def __init__(self, mode: Mode = "speech") -> None:
        self.mode = mode
        self.raw = ""
        self.position = 0
        self.sent = ""
        self.sites: list[str] = []
        self.fenced: list[str] = []
        self.code = False
        self.line_start = True
        self.line_text = False
        self.line_prefix = ""
        self.blank = False
        self.space = False
        self.bulleted = False

    def feed(self, text: str, *, final: bool = False) -> str:
        before = len(self.sent)
        self.raw += text.translate(MARKERS)
        while True:
            region = self.raw[self.position :]
            newline = region.find("\n")
            if newline >= 0:
                self.consume(region[:newline], complete=True)
                self.position += newline + 1
                continue
            if final:
                if region or not self.line_start:
                    self.consume(region, complete=True)
                self.position = len(self.raw)
            else:
                cut = self.safe_cut(region)
                if cut:
                    self.consume(region[:cut], complete=False)
                    self.position += cut
            break
        if final and not re.search(r"\w", self.sent):
            self.sent += self.fallback()
        return self.sent[before:]

    def fallback(self) -> str:
        if self.mode == "speech" and self.fenced:
            lines = self.fenced
        elif self.sites and self.mode == "speech":
            lines = [" and ".join(self.sites) + "."]
        else:
            lines = self.sites
        return ("\n" if self.sent and lines else "") + "\n".join(lines)

    def safe_cut(self, region: str) -> int:
        if self.code:
            return 0
        if self.line_start:
            head = region.lstrip(" \t")
            if (
                not head
                or head.startswith(("|", "```", "~~~"))
                or RULE_START.match(head)
                or re.fullmatch(r"[-*_]{1,2}", head)
            ):
                return 0
        end = max(region.rfind(" "), region.rfind("\t")) + 1
        hold = hold_from(region[:end])
        return end if hold is None else hold

    def consume(self, part: str, *, complete: bool) -> None:
        if self.line_start:
            self.start_line(part, complete)
        else:
            self.emit(self.inline(self.unboxed(part)))
        if complete:
            self.end_line(part)

    def start_line(self, part: str, complete: bool) -> None:
        if FENCE.match(part):
            self.code = not self.code
            self.line_start = False
            return
        if self.code:
            if self.mode == "display" and part.strip():
                self.emit_raw(part.rstrip())
            elif part.strip():
                self.fenced.append(part.strip())
            self.line_start = False
            return
        if complete and RULE.fullmatch(part):
            if self.mode == "display":
                self.emit_raw("---")
            self.line_start = False
            return
        stripped = part.strip()
        if complete and len(stripped) > 1 and stripped[0] == stripped[-1] == "|":
            self.table_row(stripped)
            self.line_start = False
            return
        body = part
        if heading := HEADING.match(body):
            body = body[heading.end() :]
        elif quote := QUOTE.match(body):
            body = body[quote.end() :]
        if bullet := BULLET.match(body):
            body = body[bullet.end() :]
            self.line_prefix = bullet.group(1) + "- "
            self.bulleted = True
            body = self.unboxed(body)
        elif number := NUMBER.match(body):
            body = body[number.end() :]
            self.line_prefix = number.group(1) + number.group(2) + ". "
        if part.strip():
            self.line_start = False
        self.emit(self.inline(body))

    def unboxed(self, part: str) -> str:
        if not self.bulleted or self.line_text:
            return part
        if box := TASK_BOX.match(part):
            part = part[box.end() :]
        if part.strip():
            self.bulleted = False
        return part

    def table_row(self, row: str) -> None:
        cells = [self.inline(cell).strip() for cell in row.strip("|").split("|")]
        if all(TABLE_SEPARATOR.fullmatch(cell) or not cell for cell in cells):
            return
        joiner = ", " if self.mode == "speech" else " | "
        self.emit(joiner.join(cell for cell in cells if cell))

    def end_line(self, part: str) -> None:
        if self.line_text and self.mode == "speech" and SPOKEN_ENDING.search(self.sent):
            self.sent += "."
        if not self.line_text and not part.strip() and self.sent:
            self.blank = True
        self.line_start = True
        self.line_text = False
        self.line_prefix = ""
        self.space = False
        self.bulleted = False

    def emit_raw(self, text: str) -> None:
        if self.sent:
            self.sent += "\n\n" if self.blank and self.mode == "display" else "\n"
        self.blank = False
        self.sent += text
        self.line_text = True

    def emit(self, text: str) -> None:
        trimmed = text.strip(" \t")
        if not trimmed:
            self.space = self.space or bool(text)
            return
        if not self.line_text:
            if trimmed[0] == "\x03":
                trimmed = trimmed[2:].lstrip()
            if not trimmed:
                return
            prefix = self.line_prefix if self.mode == "display" else ""
            self.emit_raw(prefix + trimmed)
        else:
            if trimmed[0] == "\x03":
                trimmed = trimmed[1:]
                if self.sent[-1] in ".!?":
                    trimmed = trimmed[1:].lstrip()
            if (self.space or text[0] in " \t") and not CLOSING.match(trimmed):
                self.sent += " "
            self.sent += trimmed
        self.space = text[-1] in " \t"

    def remember(self, url: str) -> None:
        name = site(url)
        if name and name not in self.sites:
            self.sites.append(name)

    def link(self, match: re.Match) -> str:
        label = match.group(1).strip()
        target = (match.group(2).split() or [""])[0]
        self.remember(target)
        if not label or label.isdigit():
            return "\x00"
        if DOMAIN.fullmatch(label.strip("`*_")):
            return "\x01" + (site(label.strip("`*_")) or site(target)) + "\x02"
        return label

    def bare_url(self, match: re.Match) -> str:
        url, tail = split_url(match.group(0))
        self.remember(url)
        return "\x01" + site(url) + "\x02" + tail

    def inline(self, text: str) -> str:
        text = re.sub(r"[ \t]+", " ", text)
        text = TAG.sub(
            lambda tag: " " if BLOCK_TAG.fullmatch(tag.group(0)) else "", text
        )
        text = ENTITY.sub(lambda entity: ENTITIES[entity.group(0)], text)
        text = IMAGE.sub("\x00", text)
        text = LINK.sub(self.link, text)
        text = URL.sub(self.bare_url, text)
        text = GROUP.sub("\x00", text)
        text = re.sub(r"([.!?])\x00[.,;:]", r"\1", text)
        text = re.sub(r"^ ?\x00(?=[.,;:])", "\x03", text)
        text = MARKED.sub(r"\1", text.replace("\x00", " "))
        text = FOOTNOTE.sub("", text)
        text = EMOJI.sub("", text)
        text = unwrap_emphasis(text).replace("`", "")
        text = re.sub(r"[ \t]+", " ", text)
        return SPACE_BEFORE_PUNCTUATION.sub(r"\1", text)


def for_speech(text: str) -> str:
    return PlainStream("speech").feed(text, final=True)


def for_display(text: str, final: bool = True) -> str:
    return PlainStream("display").feed(text, final=final)


def screen_link(match: re.Match) -> str:
    label = match.group(1).strip()
    if not label or label.isdigit():
        return "\x00"
    if DOMAIN.fullmatch(label):
        return "\x01" + label + "\x02"
    return label


def for_screen(text: str) -> str:
    shown = LINK.sub(screen_link, text.translate(MARKERS))
    shown = GROUP.sub("\x00", shown)
    shown = MARKED.sub(r"\1", shown.replace("\x00", " "))
    shown = CODE_SPAN.sub(r"\1", unwrap_emphasis(shown))
    shown = shown.translate(SCREEN_ASCII)
    shown = re.sub(r"[ \t]+", " ", shown)
    shown = SPACE_BEFORE_PUNCTUATION.sub(r"\1", shown).strip()
    if not re.search(r"\w", shown) and text:
        return text
    return shown
