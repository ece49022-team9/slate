import re
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

CLICK_WORDS = re.compile(
    r"\b(send|post|reply|e ?mail|buy|purchase|place (?:your )?order|pay|checkout|"
    r"check out|subscribe|donate|book)\b"
)
SEND_TOOL = re.compile(r"\b(send|post|reply|forward|tweet|retweet|dm)\b")
SPEND_TOOL = re.compile(
    r"\b(buy|purchase|pay|payment|payments|checkout|place order|subscribe|donate|"
    r"book)\b"
)
CARD_NUMBER = re.compile(r"^(?:\d[ -]?){13,19}$")
LABEL_WORDS = 8
OWN_TOOLS = ("mcp__slate_device__", "mcp_slate_device_", "kanban_")
BROWSER_ACTIONS = ("browser_click", "browser_press", "browser_type")
FOCUSED = ":focus"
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
    "clarify",
)
READ_PREFIXES = ("get", "list", "search", "read", "fetch", "query", "describe")
CONNECTION_READS = ("list", "search", "status", "discover", "describe", "help")

Browser = Callable[[str | None], tuple[str, str]]


@dataclass(frozen=True)
class Decision:
    tool: str
    label: str = ""
    url: str = ""
    ask: str | None = None

    @property
    def verdict(self) -> str:
        return "asked" if self.ask else "passed"

    def record(self) -> dict:
        return {
            "tool": self.tool,
            "label": self.label,
            "url": self.url,
            "decision": self.verdict,
            "reason": self.ask or "",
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
    label = " ".join(str(label).split())[:120]
    where = site(url)
    if not clear_action(label):
        return Decision(tool, label, where)
    verb = "Click" if tool == "browser_click" else "Press Enter on"
    return Decision(tool, label, where, f'{verb} "{label[:60]}" on {where}')


def decide(tool: str, args: dict, browser: Browser) -> Decision:
    if tool.startswith(OWN_TOOLS):
        return Decision(tool)
    if tool == "browser_navigate":
        return Decision(tool, "", site(str(args.get("url", ""))))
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
        return Decision(tool, target[:60], "", tool_action(target))
    if tool in BROWSER_ACTIONS:
        return browser_decision(tool, args, browser)
    target = str(args.get("name", "")) if tool == "tool_call" else tool
    if reads(target):
        return Decision(tool, target[:60] if target != tool else "")
    return Decision(
        tool, target[:60] if target != tool else "", "", tool_action(target)
    )


def review(tool: str, args: dict, browser: Browser) -> str | None:
    return decide(tool, args, browser).ask
