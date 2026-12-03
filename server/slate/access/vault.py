import base64
import hashlib
import json
import logging
import os
import re
import secrets
import time
from collections.abc import Callable
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs, urlsplit

import httpx
import websockets
from cryptography.fernet import Fernet, InvalidToken

from slate.agent.runtime import BROWSER as BROWSER_STATE
from slate.tasks.store import Store

logger = logging.getLogger("slate.vault")

VAULT_ID = re.compile(r"[0-9a-f]{16}")
VAULT_PREFIX = "vault:"
MASKED_PREVIEW = "•" * 8
MAX_LABEL = 80
MAX_SITE = 200
MAX_USERNAME = 200
MAX_KEY_NAME = 120
MAX_NOTES = 500
MAX_SECRET = 4096
MAX_SELECTOR = 256

VaultKind = Literal["login", "secret"]

FILL_SCRIPT = """
(() => {
  const payload = __PAYLOAD__;
  const isVisible = (el) => {
    if (!el || el.disabled || el.readOnly) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden') return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };
  const findFirst = (root, selectors) => {
    for (const sel of selectors) {
      let nodes;
      try { nodes = root.querySelectorAll(sel); } catch { continue; }
      for (const el of nodes) {
        if (el instanceof HTMLInputElement && isVisible(el)) return el;
      }
    }
    return null;
  };
  const setVal = (el, val) => {
    const proto = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');
    if (proto && proto.set) proto.set.call(el, val);
    else el.value = val;
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
  };
  const passSelectors = payload.passwordSelector
    ? [payload.passwordSelector]
    : ['input[type="password"]'];
  const passEl = findFirst(document, passSelectors);
  const userSelectors = payload.usernameSelector
    ? [payload.usernameSelector]
    : [
        'input[autocomplete="username"]',
        'input[type="email"]',
        'input[name*="user" i]',
        'input[name*="email" i]',
        'input[name*="login" i]',
        'input[id*="user" i]',
        'input[id*="email" i]',
        'input[id*="login" i]',
        'input[type="text"]',
      ];
  let userEl = null;
  if (passEl && passEl.form) {
    userEl = findFirst(passEl.form, userSelectors);
  }
  if (!userEl) {
    userEl = findFirst(document, userSelectors);
  }
  let usernameFilled = false;
  let passwordFilled = false;
  let submitted = false;
  if (userEl && payload.username) {
    userEl.focus();
    setVal(userEl, payload.username);
    usernameFilled = true;
  }
  if (passEl && payload.password) {
    passEl.focus();
    setVal(passEl, payload.password);
    passwordFilled = true;
  }
  if (payload.submit && (passwordFilled || usernameFilled)) {
    const form = (passEl && passEl.form) || (userEl && userEl.form);
    if (form && typeof form.requestSubmit === 'function') {
      form.requestSubmit();
      submitted = true;
    } else if (form) {
      form.submit();
      submitted = true;
    }
  }
  return {
    username_filled: usernameFilled,
    password_filled: passwordFilled,
    submitted,
    url: String(window.location.href || ''),
  };
})()
"""


class VaultError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def clean_line(value: str, field: str, max_len: int, required: bool = True) -> str:
    cleaned = value.strip()
    if required and not cleaned:
        raise VaultError(400, f"{field} is required")
    if len(cleaned) > max_len:
        raise VaultError(400, f"{field} must be at most {max_len} characters")
    if has_control_chars(cleaned):
        raise VaultError(400, f"{field} contains invalid characters")
    return cleaned


def clean_notes(value: str) -> str:
    cleaned = value.strip()
    if len(cleaned) > MAX_NOTES:
        raise VaultError(400, f"Notes must be at most {MAX_NOTES} characters")
    if "\x00" in cleaned:
        raise VaultError(400, "Notes contains invalid characters")
    return cleaned


def derive_fernet() -> Fernet:
    raw = os.environ.get("SLATE_VAULT_KEY") or os.environ.get("SLATE_OWNER_KEY") or ""
    if not raw:
        logger.error("slate.vault: encryption key missing")
        raise VaultError(503, "Vault encryption key is not configured")
    digest = hashlib.sha256(b"slate.vault.v1:" + raw.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def metadata(item_id: str, record: dict) -> dict:
    return {
        "id": item_id,
        "kind": record["kind"],
        "label": record["label"],
        "site": record.get("site", ""),
        "username": record.get("username", ""),
        "key_name": record.get("key_name", ""),
        "notes": record.get("notes", ""),
        "masked_preview": MASKED_PREVIEW,
        "created_at": record["created_at"],
        "updated_at": record["updated_at"],
    }


def normalize_host(site: str) -> str:
    raw = site.strip().lower()
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"https://{raw}"
    host = (urlsplit(raw).hostname or "").lower()
    return host.removeprefix("www.")


def site_matches_url(site: str, page_url: str) -> bool:
    expected = normalize_host(site)
    if not expected:
        return True
    actual = (urlsplit(page_url).hostname or "").lower().removeprefix("www.")
    if not actual:
        return False
    return actual == expected or actual.endswith(f".{expected}")


def browser_cdp_url(state_path: Path = BROWSER_STATE) -> str | None:
    env_url = os.environ.get("SLATE_BROWSER_CDP_URL", "").strip()
    if env_url:
        return env_url
    if not state_path.exists():
        return None
    try:
        data = json.loads(state_path.read_text())
    except (OSError, ValueError):
        return None
    url = data.get("cdp_url")
    return url if isinstance(url, str) and url else None


def pick_page_target(targets: list[dict]) -> dict | None:
    pages = [
        t
        for t in targets
        if isinstance(t, dict)
        and t.get("type") == "page"
        and isinstance(t.get("webSocketDebuggerUrl"), str)
        and t.get("webSocketDebuggerUrl")
    ]
    if not pages:
        return None
    for page in pages:
        url = str(page.get("url", ""))
        if url and not url.startswith(("about:", "chrome:", "devtools:")):
            return page
    return pages[0]


async def fill_browser_page(
    *,
    site: str,
    username: str,
    password: str,
    username_selector: str = "",
    password_selector: str = "",
    submit: bool = False,
    cdp_url: str | None = None,
) -> dict:
    resolved_cdp = cdp_url or browser_cdp_url()
    if not resolved_cdp:
        raise VaultError(503, "No live browser session is open to fill credentials")
    parts = urlsplit(resolved_cdp)
    token = parse_qs(parts.query).get("_modal_connect_token", [""])[0]
    http_scheme = "http" if parts.scheme in ("ws", "http") else "https"
    ws_scheme = "ws" if http_scheme == "http" else "wss"
    http_base = f"{http_scheme}://{parts.netloc}"
    headers = {"Authorization": f"Bearer {token}"} if token else {}

    try:
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(f"{http_base}/json/list", headers=headers)
            response.raise_for_status()
            targets = response.json()
    except (httpx.HTTPError, ValueError) as error:
        logger.warning("slate.vault: could not query browser targets: %r", error)
        raise VaultError(503, "Could not reach the live browser") from error

    target = pick_page_target(targets if isinstance(targets, list) else [])
    if target is None:
        raise VaultError(409, "No open browser tab is available to fill credentials")

    page_url = str(target.get("url", ""))
    if not site_matches_url(site, page_url):
        actual = (urlsplit(page_url).hostname or "blank").removeprefix("www.")
        expected = normalize_host(site)
        raise VaultError(
            409,
            f"Active browser tab ({actual}) does not match saved site {expected}",
        )

    ws_path = urlsplit(target["webSocketDebuggerUrl"]).path
    page_ws = f"{ws_scheme}://{parts.netloc}{ws_path}"
    if token:
        page_ws += f"?_modal_connect_token={token}"

    payload = json.dumps(
        {
            "username": username,
            "password": password,
            "usernameSelector": username_selector,
            "passwordSelector": password_selector,
            "submit": submit,
        }
    )
    expression = FILL_SCRIPT.replace("__PAYLOAD__", payload)
    request_msg = json.dumps(
        {
            "id": 1,
            "method": "Runtime.evaluate",
            "params": {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": False,
            },
        }
    )

    try:
        async with websockets.connect(
            page_ws, max_size=8 * 1024 * 1024, open_timeout=5
        ) as socket:
            await socket.send(request_msg)
            raw_reply = None
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                frame = await socket.recv()
                parsed = json.loads(frame)
                if parsed.get("id") == 1:
                    raw_reply = parsed
                    break
    except (OSError, TimeoutError, ValueError, websockets.WebSocketException) as error:
        logger.warning("slate.vault: browser fill connection failed: %r", error)
        raise VaultError(503, "Could not communicate with the live browser") from error

    if not raw_reply or "error" in raw_reply:
        raise VaultError(502, "Browser rejected the credential fill request")
    result = raw_reply.get("result", {})
    if "exceptionDetails" in result:
        raise VaultError(502, "Browser page failed while filling credentials")
    value = result.get("result", {}).get("value")
    if not isinstance(value, dict):
        raise VaultError(502, "Browser returned an unexpected fill response")
    if not value.get("username_filled") and not value.get("password_filled"):
        raise VaultError(
            409, "Could not find a visible login or password field on the current page"
        )
    return {
        "filled": True,
        "username_filled": bool(value.get("username_filled")),
        "password_filled": bool(value.get("password_filled")),
        "submitted": bool(value.get("submitted")),
        "url": str(value.get("url") or page_url),
        "site": site,
        "note": (
            "Credentials were entered directly into the browser without exposing "
            "the password. Never repeat passwords aloud or show them on Slate's screen."
        ),
    }


class Vault:
    def __init__(
        self,
        store: Store,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.clock = clock

    async def _load_record(self, item_id: str) -> dict:
        if not VAULT_ID.fullmatch(item_id):
            raise VaultError(404, "No such vault item")
        record = await self.store.get(f"{VAULT_PREFIX}{item_id}")
        if record is None or record.get("deleted_at") or "ciphertext" not in record:
            raise VaultError(404, "No such vault item")
        return record

    def _decrypt(self, item_id: str, ciphertext: str) -> str:
        cipher = derive_fernet()
        try:
            return cipher.decrypt(ciphertext.encode("ascii")).decode("utf-8")
        except (InvalidToken, UnicodeDecodeError, ValueError) as error:
            logger.warning("slate.vault: decrypt failed for item %s", item_id)
            raise VaultError(
                422, "Could not decrypt vault item with the current key"
            ) from error

    async def list_items(self) -> list[dict]:
        found: list[dict] = []
        for key, record in await self.store.items(VAULT_PREFIX):
            if record.get("deleted_at") or "kind" not in record:
                continue
            item_id = key.removeprefix(VAULT_PREFIX)
            if not VAULT_ID.fullmatch(item_id):
                continue
            found.append(metadata(item_id, record))
        found.sort(key=lambda item: (-item["updated_at"], item["id"]))
        return found

    async def create(
        self,
        *,
        kind: VaultKind,
        label: str,
        secret: str,
        site: str = "",
        username: str = "",
        key_name: str = "",
        notes: str = "",
    ) -> dict:
        if kind not in ("login", "secret"):
            raise VaultError(400, "Item kind must be login or secret")
        cleaned_label = clean_line(label, "Label", MAX_LABEL)
        cleaned_notes = clean_notes(notes)
        if not secret:
            raise VaultError(400, "Secret value is required")
        if len(secret) > MAX_SECRET:
            raise VaultError(
                400, f"Secret value must be at most {MAX_SECRET} characters"
            )
        if kind == "login":
            cleaned_site = clean_line(site, "Site", MAX_SITE)
            cleaned_username = clean_line(username, "Username", MAX_USERNAME)
            cleaned_key_name = ""
        else:
            cleaned_site = ""
            cleaned_username = ""
            cleaned_key_name = clean_line(key_name, "Key name", MAX_KEY_NAME)

        cipher = derive_fernet()
        ciphertext = cipher.encrypt(secret.encode("utf-8")).decode("ascii")
        now = self.clock()
        item_id = secrets.token_hex(8)
        record = {
            "kind": kind,
            "label": cleaned_label,
            "site": cleaned_site,
            "username": cleaned_username,
            "key_name": cleaned_key_name,
            "notes": cleaned_notes,
            "ciphertext": ciphertext,
            "created_at": now,
            "updated_at": now,
        }
        await self.store.put(f"{VAULT_PREFIX}{item_id}", record)
        logger.info("slate.vault: saved %s item %s", kind, item_id)
        return metadata(item_id, record)

    async def delete(self, item_id: str) -> None:
        await self._load_record(item_id)
        await self.store.put(f"{VAULT_PREFIX}{item_id}", {"deleted_at": self.clock()})
        logger.info("slate.vault: removed item %s", item_id)

    async def verify(self, item_id: str) -> dict:
        record = await self._load_record(item_id)
        plaintext = self._decrypt(item_id, record["ciphertext"])
        logger.info("slate.vault: verified item %s", item_id)
        return {"ok": True, "length": len(plaintext)}

    async def resolve(self, item_id: str) -> dict:
        record = await self._load_record(item_id)
        plaintext = self._decrypt(item_id, record["ciphertext"])
        kind = record["kind"]
        logger.info("slate.vault: resolved %s item %s", kind, item_id)
        if kind == "login":
            return {
                "id": item_id,
                "kind": "login",
                "label": record["label"],
                "site": record.get("site", ""),
                "username": record.get("username", ""),
                "password": plaintext,
                "note": (
                    "Prefer fill_vault_login for browser sign-ins so passwords stay "
                    "out of context. Never repeat this password aloud, save it to "
                    "memory, log it, or display it on Slate's screen."
                ),
            }
        return {
            "id": item_id,
            "kind": "secret",
            "label": record["label"],
            "key_name": record.get("key_name", ""),
            "notes": record.get("notes", ""),
            "value": plaintext,
            "note": (
                "Use this secret silently in your tool call. Never repeat it aloud, "
                "save it to memory, log it, or display it on Slate's screen."
            ),
        }

    async def fill_login(
        self,
        item_id: str,
        *,
        username_selector: str = "",
        password_selector: str = "",
        submit: bool = False,
    ) -> dict:
        record = await self._load_record(item_id)
        if record.get("kind") != "login":
            raise VaultError(400, "Only site login items can be filled into a browser")
        cleaned_user_sel = clean_line(
            username_selector, "Username selector", MAX_SELECTOR, required=False
        )
        cleaned_pass_sel = clean_line(
            password_selector, "Password selector", MAX_SELECTOR, required=False
        )
        plaintext = self._decrypt(item_id, record["ciphertext"])
        result = await fill_browser_page(
            site=record.get("site", ""),
            username=record.get("username", ""),
            password=plaintext,
            username_selector=cleaned_user_sel,
            password_selector=cleaned_pass_sel,
            submit=submit,
        )
        logger.info("slate.vault: filled browser login for item %s", item_id)
        return result
