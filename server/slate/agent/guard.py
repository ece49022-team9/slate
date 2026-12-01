import re
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

SEND = re.compile(
    r"\b(send|post|publish|reply|tweet|retweet|dm|email|forward|invite|share|comment)\b"
)
SPEND = re.compile(
    r"\b(buy|purchase|checkout|check out|place (?:your )?order|order now|pay|payment|"
    r"subscribe|donate|book now|reserve|confirm (?:purchase|order|booking)|"
    r"complete (?:purchase|order)|transfer|tip|bid|add to cart and checkout)\b"
)
SEARCH_SECONDS = 6.0
SEARCH_SLOT = "_parallel_client"
CHECKOUT_URL = re.compile(r"(checkout|payment|/pay\b|/cart\b|billing)")
CARD_NUMBER = re.compile(r"^(?:\d[ -]?){13,19}$")
OWN_TOOLS = ("mcp__slate_device__", "mcp_slate_device_", "kanban_")
BROWSER_ACTIONS = ("browser_click", "browser_press")
NAVIGATION_KEYS = (
    "tab",
    "shift+tab",
    "arrowup",
    "arrowdown",
    "arrowleft",
    "arrowright",
    "up",
    "down",
    "left",
    "right",
    "escape",
    "esc",
    "pageup",
    "pagedown",
    "home",
    "end",
)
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
RUNS_CODE = ("terminal", "process_manage", "execute_code")
CONNECTION_READS = ("list", "search", "status", "discover", "describe", "help")
READ_ONLY_PAGES = (
    ("wikipedia.org", ("/wiki/",)),
    ("google.com", ("/search",)),
    ("bing.com", ("/search",)),
    ("duckduckgo.com", ("/",)),
    ("weather.gov", ("/",)),
)


def read_only_page(netloc: str, path: str) -> bool:
    host = netloc.lower().split(":")[0]
    for suffix, prefixes in READ_ONLY_PAGES:
        if host == suffix or host.endswith("." + suffix):
            return path.startswith(prefixes)
    return False


def words(name: str) -> str:
    return " ".join(part for part in re.split(r"[^a-z]+", name.lower()) if part)


def reads(name: str) -> bool:
    if name in READS:
        return True
    short = name.rsplit("__", 1)[-1].lower()
    return short.startswith(READ_PREFIXES)


def review(
    tool: str, args: dict, browser: Callable[[str | None], tuple[str, str]]
) -> str | None:
    if tool.startswith(OWN_TOOLS):
        return None
    if tool in RUNS_CODE:
        if tool == "execute_code":
            return "Run a Python script that can reach the internet and other tools"
        command = " ".join(str(args.get("command") or args.get("action") or "").split())
        return f"Run a terminal command: {command[:80] or tool}"
    if tool == "manage_connections":
        action = str(args.get("action") or "").lower()
        if action not in CONNECTION_READS:
            target = args.get("tool") or args.get("name") or args.get("app") or action
            return f"Use a connected app: {str(target)[:60]}"
        return None
    if tool == "send_message":
        return f"Send a message to {args.get('target') or 'a contact'}"
    if tool == "browser_type":
        if CARD_NUMBER.match(str(args.get("text", "")).strip()):
            return "Enter a payment card number"
        return None
    if tool in BROWSER_ACTIONS:
        label, url = browser(args.get("ref") if tool == "browser_click" else None)
        label = " ".join(label.lower().split())
        parts = urlsplit(url)
        safe = read_only_page(parts.netloc, parts.path)
        url = parts.netloc + parts.path
        if tool == "browser_press":
            key = "".join(str(args.get("key", "")).lower().split())
            if key in NAVIGATION_KEYS or safe:
                return None
            if CHECKOUT_URL.search(url.lower()):
                return f"Submit a checkout or payment page ({url})"
            return f"Submit a form on {url}"
        if SPEND.search(label):
            return f'Click "{label[:60]}" on {url}, which may spend money'
        if SEND.search(label):
            return f'Click "{label[:60]}" on {url}, which may send a message'
        if safe:
            return None
        return f'Click "{label[:60]}" on {url}'
    target = str(args.get("name", "")) if tool == "tool_call" else tool
    if reads(target):
        return None
    name = words(target.rsplit("__", 1)[-1]) or tool
    if SPEND.search(name):
        return f"Run {name}, which may spend money"
    if SEND.search(name):
        return f"Run {name}, which may send a message"
    return f"Run {name}, which may change something"


def bounded(client: Any) -> bool:
    return (
        getattr(client, "timeout", None) == SEARCH_SECONDS
        and getattr(client, "max_retries", None) == 0
    )


def bound_search(web_tools: Any, key: str | None, build: Callable[[], Any]) -> bool:
    if not key:
        return False
    held = getattr(web_tools, SEARCH_SLOT, None)
    if held is not None and held[0] == key and bounded(held[1]):
        return False
    client = build().with_options(timeout=SEARCH_SECONDS, max_retries=0)
    setattr(web_tools, SEARCH_SLOT, (key, client))
    return True
