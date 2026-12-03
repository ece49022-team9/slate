import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from urllib.parse import urlsplit

CLICK_WORDS = re.compile(
    r"\b(send|post|reply|e ?mail|buy|purchase|place (?:your )?order|pay|checkout|"
    r"check out|subscribe|donate|book)\b"
)
SEND_TOOL = re.compile(
    r"\b(send|post|reply|forward|tweet|retweet|dm|invite|share|notify|respond|rsvp)\b"
)
PEOPLE_KEYS = (
    "attendees",
    "guests",
    "invitees",
    "participants",
    "attendee_emails",
    "guest_emails",
    "add_attendees",
    "add_guests",
)
NOTIFY_KEYS = (
    "send_updates",
    "sendupdates",
    "send_notifications",
    "sendnotifications",
    "send_notification_email",
    "sendnotificationemail",
    "notify",
    "notify_attendees",
    "notify_guests",
    "send_invites",
    "send_invitations",
)
QUIET = ("", "none", "false", "0", "no")
NESTED_DEPTH = 4
SPEND_TOOL = re.compile(
    r"\b(buy|purchase|pay|payment|payments|checkout|place order|subscribe|donate|"
    r"book)\b"
)
CARD_NUMBER = re.compile(r"^(?:\d[ -]?){13,19}$")
LABEL_WORDS = 8
OWN_TOOLS = ("mcp__slate_device__", "mcp_slate_device_", "kanban_")
BROWSER_ACTIONS = ("browser_click", "browser_press", "browser_type")
FOCUSED = ":focus"
POINT = "point:"
SCRIPT_TOOLS = ("browser_console", "browser_exec")
SCRIPT_ACTION = re.compile(
    r"\b(click|submit|requestSubmit|request_submit|dispatchEvent|dispatch_event|"
    r"press|tap)\s*\(|\bnew\s+(Mouse|Keyboard|Pointer|Submit|Touch)Event\b"
)
CARD_IN_TEXT = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
CDP_SCRIPTS = {
    "Runtime.evaluate": "expression",
    "Runtime.compileScript": "expression",
    "Runtime.callFunctionOn": "functionDeclaration",
}
CDP_POINTERS = ("Input.dispatchMouseEvent", "Input.emulateTouchFromMouseEvent")
PRESSING = ("keyDown", "rawKeyDown", "char")
STEER = (
    "Slate can't check a click, key press or form submit made from a script, so "
    "this did not run. Use browser_click or browser_press on the element instead."
)
ACTIVATING_KEYS = ("enter", "return", "numpadenter", "space", " ")
READS = (
    "web_search",
    "web_extract",
    "browser_navigate",
    "browser_snapshot",
    "browser_vision",
    "browser_get_images",
    "browser_console",
    "browser_scroll",
    "browser_back",
    "browser_wait",
    "read_file",
    "search_files",
    "session_search",
    "vision_analyze",
    "skill_view",
    "skills_list",
    "todo_list",
    "memory",
    "memory_search",
    "memory_read",
    "memory_save",
    "memory_forget",
    "clarify",
)
READ_PREFIXES = ("get", "list", "search", "read", "fetch", "query", "describe")
CONNECTION_READS = ("list", "search", "status", "discover", "describe", "help")
GOOGLE_TOOLS = ("mcp__slate_google__", "mcp_slate_google_")
GOOGLE_READS = (
    "calendar_events",
    "calendar_free_times",
    "gmail_search",
    "gmail_read",
    "gmail_find_address",
)
WEEKDAY_NAMES = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)
SUMMARY_CHARS = 140
RELATIVE_DAYS = ("today", "tomorrow", "tonight")

Browser = Callable[[str | None], tuple[str, str]]


@dataclass(frozen=True)
class Decision:
    tool: str
    label: str = ""
    url: str = ""
    ask: str | None = None
    block: str | None = None

    @property
    def verdict(self) -> str:
        if self.block:
            return "blocked"
        return "asked" if self.ask else "passed"

    def record(self) -> dict:
        return {
            "tool": self.tool,
            "label": self.label,
            "url": self.url,
            "decision": self.verdict,
            "reason": self.ask or self.block or "",
        }


def words(name: str) -> str:
    split = re.sub(r"([a-z])([A-Z])", r"\1 \2", name)
    return " ".join(part for part in re.split(r"[^a-z]+", split.lower()) if part)


def reads(name: str) -> bool:
    if name in READS:
        return True
    short = name.rsplit("__", 1)[-1].lower()
    return short.startswith(READ_PREFIXES)


def site(url: str) -> str:
    parts = urlsplit(url)
    return parts.netloc + parts.path


def clear_action(label: str) -> bool:
    said = words(label)
    return len(said.split()) <= LABEL_WORDS and bool(CLICK_WORDS.search(said))


def tool_action(name: str) -> str | None:
    said = words(name.rsplit("__", 1)[-1])
    if SPEND_TOOL.search(said):
        return f"Run {said}, which spends money"
    if SEND_TOOL.search(said):
        return f"Run {said}, which sends a message"
    return None


def people(value: object) -> int:
    if isinstance(value, str):
        return len([part for part in re.split(r"[,;]", value) if part.strip()])
    if isinstance(value, list | tuple):
        return sum(
            0 if isinstance(entry, dict) and entry.get("self") else 1
            for entry in value
            if entry
        )
    return 0


def invited(args: object, depth: int = 0) -> int:
    if depth > NESTED_DEPTH:
        return 0
    if isinstance(args, list | tuple):
        return max((invited(entry, depth + 1) for entry in args), default=0)
    if not isinstance(args, dict):
        return 0
    found = 0
    for key, value in args.items():
        name = str(key).lower()
        if name in PEOPLE_KEYS:
            found = max(found, people(value))
        elif name in NOTIFY_KEYS and str(value).strip().lower() not in QUIET:
            found = max(found, 1)
        elif isinstance(value, dict | list | tuple):
            found = max(found, invited(value, depth + 1))
    return found


def change_action(name: str, args: dict) -> str | None:
    if found := tool_action(name):
        return found
    count = invited(args)
    if not count:
        return None
    said = words(name.rsplit("__", 1)[-1]) or name
    others = "1 other person" if count == 1 else f"{count} other people"
    return f"Run {said}, which invites or notifies {others}"


def activates(key: str) -> bool:
    pressed = str(key).lower()
    if pressed == " ":
        return True
    pressed = "".join(pressed.split())
    return pressed.rsplit("+", 1)[-1] in ACTIVATING_KEYS


def browser_decision(tool: str, args: dict, browser: Browser) -> Decision:
    if tool == "browser_type":
        _, url = browser(None)
        if CARD_NUMBER.match(str(args.get("text", "")).strip()):
            return Decision(
                tool, "card number", site(url), "Enter a payment card number"
            )
        return Decision(tool, "", site(url))
    if tool == "browser_click":
        label, url = browser(args.get("ref"))
    elif tool == "browser_press" and activates(args.get("key", "")):
        label, url = browser(FOCUSED)
    else:
        _, url = browser(None)
        key = str(args.get("key", ""))
        return Decision(tool, key[:20] if len(key) > 1 else "", site(url))
    verb = "Click" if tool == "browser_click" else "Press Enter on"
    return labelled(tool, label, url, verb)


def luhn(digits: str) -> bool:
    total = 0
    for position, digit in enumerate(reversed(digits)):
        value = int(digit) * (2 if position % 2 else 1)
        total += value - 9 if value > 9 else value
    return total % 10 == 0


def has_card(text: str) -> bool:
    return any(
        luhn(re.sub(r"\D", "", found.group())) for found in CARD_IN_TEXT.finditer(text)
    )


def script_decision(tool: str, script: str, browser: Browser) -> Decision:
    if has_card(script):
        _, url = browser(None)
        return Decision(tool, "script", site(url), "Enter a payment card number")
    if SCRIPT_ACTION.search(script):
        _, url = browser(None)
        return Decision(tool, "script", site(url), block=STEER)
    return Decision(tool, "script")


def labelled(tool: str, label: str, url: str, verb: str) -> Decision:
    label = " ".join(str(label).split())[:120]
    where = site(url)
    if not clear_action(label):
        return Decision(tool, label, where)
    return Decision(tool, label, where, f'{verb} "{label[:60]}" on {where}')


def point(value: object) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def cdp_decision(tool: str, args: dict, browser: Browser) -> Decision:
    method = str(args.get("method") or "")
    params = args.get("params") if isinstance(args.get("params"), dict) else {}
    if method in CDP_SCRIPTS:
        return script_decision(
            tool, str(params.get(CDP_SCRIPTS[method]) or ""), browser
        )
    touches = params.get("touchPoints") or [{}]
    first = touches[0] if isinstance(touches[0], dict) else {}
    pressed = (method in CDP_POINTERS and params.get("type") == "mousePressed") or (
        method == "Input.dispatchTouchEvent" and params.get("type") == "touchStart"
    )
    if pressed:
        spot = params if method in CDP_POINTERS else first
        x, y = point(spot.get("x")), point(spot.get("y"))
        if x is None or y is None:
            return Decision(tool, method)
        label, url = browser(f"{POINT}{x},{y}")
        return labelled(tool, label, url, "Click")
    if method == "Input.dispatchKeyEvent" and params.get("type") in PRESSING:
        key = " ".join(
            str(params.get(name) or "") for name in ("key", "code")
        ).strip() or str(params.get("text") or "")
        if key in ("\r", "\n", " ") or any(activates(part) for part in key.split()):
            label, url = browser(FOCUSED)
            return labelled(tool, label, url, "Press Enter on")
        return Decision(tool, method)
    if method == "Input.insertText" and CARD_NUMBER.match(
        str(params.get("text") or "").strip()
    ):
        _, url = browser(None)
        return Decision(tool, "card number", site(url), "Enter a payment card number")
    return Decision(tool, method[:60])


def short(text: object, limit: int = 60) -> str:
    said = " ".join(str(text or "").split())
    return said if len(said) <= limit else said[: limit - 3].rstrip() + "..."


def spoken_clock(value: object) -> str:
    match = re.fullmatch(
        r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", str(value or "").strip().lower()
    )
    if not match:
        return short(value, 20)
    hour, minute, half = int(match[1]), int(match[2] or 0), match[3]
    if half == "pm" and hour < 12:
        hour += 12
    if half == "am" and hour == 12:
        hour = 0
    shown = f"{hour % 12 or 12}{f':{minute:02d}' if minute else ''}"
    return f"{shown} {'AM' if hour < 12 else 'PM'}"


def spoken_date(value: object) -> str:
    said = short(value, 20)
    match = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", said)
    if not match:
        return said
    on = date(int(match[1]), int(match[2]), int(match[3]))
    return f"{WEEKDAY_NAMES[on.weekday()]}, {on.strftime('%B')} {on.day}"


def recipients(value: object) -> list[str]:
    if isinstance(value, list | tuple):
        return [short(entry, 80) for entry in value if str(entry).strip()]
    return [
        short(part, 80) for part in re.split(r"[,;]", str(value or "")) if part.strip()
    ]


def email_decision(tool: str, args: dict) -> Decision:
    to = recipients(args.get("to"))
    copied = recipients(args.get("cc"))
    name = short(args.get("to_name"), 40)
    address = ", ".join(to) or "nobody"
    who = f"{name} at {address}" if name and len(to) == 1 else address
    if copied:
        who += f", copying {', '.join(copied)}"
    subject = short(args.get("subject"), 80) or "no subject"
    ask = f"Send email to {who}: {subject}"
    if summary := short(args.get("summary"), SUMMARY_CHARS):
        ask += f". It says {summary.rstrip('.')}"
    return Decision(tool, short(subject), "", ask)


def event_decision(tool: str, name: str, args: dict) -> Decision:
    title = short(args.get("title"), 60) or "an event"
    if name == "calendar_delete_event":
        ask = f"Delete calendar event {title}"
    elif name == "calendar_change_event":
        changes = []
        if new_title := short(args.get("new_title"), 60):
            changes.append(f"rename it {new_title}")
        if args.get("day") or args.get("start"):
            when = " ".join(
                part
                for part in (
                    spoken_date(args.get("day")) if args.get("day") else "",
                    f"at {spoken_clock(args.get('start'))}"
                    if args.get("start")
                    else "",
                )
                if part
            )
            changes.append(f"move it to {when}")
        if args.get("duration_minutes"):
            changes.append(f"make it {int(args['duration_minutes'])} minutes")
        ask = f"Change calendar event {title}: {', '.join(changes) or 'no change'}"
    else:
        on = spoken_date(args.get("day"))
        joined = "" if on.lower() in RELATIVE_DAYS else "on "
        ask = (
            f"Add calendar event {title} {joined}{on} at "
            f"{spoken_clock(args.get('start'))}"
        )
    guests = recipients(args.get("attendees"))
    if guests:
        ask += f", inviting {', '.join(guests)}"
    return Decision(tool, title, "", ask)


def google_decision(tool: str, args: dict) -> Decision:
    name = tool
    for prefix in GOOGLE_TOOLS:
        name = name.removeprefix(prefix)
    if name in GOOGLE_READS:
        return Decision(tool)
    if name == "gmail_send":
        return email_decision(tool, args)
    if name.startswith("calendar_"):
        return event_decision(tool, name, args)
    return Decision(tool, name, "", f"Run {words(name) or name}")


def decide(tool: str, args: dict, browser: Browser) -> Decision:
    if tool.startswith(OWN_TOOLS):
        return Decision(tool)
    if tool.startswith(GOOGLE_TOOLS):
        return google_decision(tool, args)
    if tool == "browser_navigate":
        return Decision(tool, "", site(str(args.get("url", ""))))
    if tool == "browser_cdp":
        return cdp_decision(tool, args, browser)
    if tool in SCRIPT_TOOLS:
        script = str(args.get("expression") or args.get("code") or "")
        if script:
            return script_decision(tool, script, browser)
    if tool in READS:
        return Decision(tool)
    if tool == "send_message":
        target = str(args.get("target") or "a contact")
        return Decision(tool, target[:60], "", f"Send a message to {target[:60]}")
    if tool == "manage_connections":
        action = str(args.get("action") or "").lower()
        target = str(args.get("tool") or args.get("name") or args.get("app") or "")
        if action in CONNECTION_READS or reads(target):
            return Decision(tool, target[:60])
        return Decision(tool, target[:60], "", change_action(target, args))
    if tool in BROWSER_ACTIONS:
        return browser_decision(tool, args, browser)
    target = str(args.get("name", "")) if tool == "tool_call" else tool
    if reads(target):
        return Decision(tool, target[:60] if target != tool else "")
    return Decision(
        tool, target[:60] if target != tool else "", "", change_action(target, args)
    )


def review(tool: str, args: dict, browser: Browser) -> str | None:
    return decide(tool, args, browser).ask
