import asyncio
import hashlib
import hmac
import logging
import os
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from slate.home import Place, stored
from slate.tasks.store import Store, open_store

logger = logging.getLogger("slate.devices")

INVITE_SECONDS = 60 * 60
CLAIM_SECONDS = 10 * 60
SESSION_SECONDS = 180 * 86400
VERIFIER = re.compile(r"[0-9a-f]{64}")
HARDWARE_ID = re.compile(r"[0-9a-f]{12}")
DEVICE_ID = re.compile(r"[0-9a-f]{16}")
CLAIM_ID = re.compile(r"[0-9a-f]{16}")
NAME = re.compile(r"[ -~]{1,32}")
USERNAME = re.compile(r"[a-zA-Z0-9._@+-]{3,64}")
PASSWORD_MIN = 8
PASSWORD_MAX = 128
SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
DUMMY_SALT = b"\x00" * 16
BENCH_HOME = "bench:home"
OWNER_COOKIE = "slate_owner"
DEVICE_ID_HEADER = "x-slate-device-id"
SESSION_ID_HEADER = "x-slate-session-id"


def digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def normalize_username(username: str) -> str:
    normalized = username.strip().lower()
    if not USERNAME.fullmatch(normalized):
        raise DeviceError(
            400, "Usernames must be 3 to 64 letters, numbers, or . _ @ + -"
        )
    return normalized


def validate_password(password: str) -> None:
    if not PASSWORD_MIN <= len(password) <= PASSWORD_MAX:
        raise DeviceError(400, "Passwords must be 8 to 128 characters")


def hash_password(password: str, salt: bytes) -> str:
    return hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    ).hex()


def shown_home(value: object) -> dict | None:
    place = stored(value)
    return place.model_dump() if place is not None else None


def public(device_id: str, record: dict) -> dict:
    return {
        "id": device_id,
        "name": record["name"],
        "hardware_id": record["hardware_id"],
        "created_at": record["created_at"],
        "linked_at": record["linked_at"],
        "last_seen_at": record.get("last_seen_at"),
        "home": shown_home(record.get("home")),
    }


class DeviceError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class SessionBindingError(DeviceError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(403, message)
        self.code = code


def claimed_identifier(
    connection: object, header_name: str, query_name: str
) -> tuple[bool, str | None]:
    headers = getattr(connection, "headers", None)
    query_params = getattr(connection, "query_params", None)
    has_header = headers is not None and header_name in headers
    has_query = query_params is not None and query_name in query_params
    if not has_header and not has_query:
        return False, None
    header_value = headers.get(header_name) if has_header else None
    query_value = query_params.get(query_name) if has_query else None
    if has_header and has_query:
        if header_value is None or query_value is None:
            return True, ""
        if not hmac.compare_digest(header_value, query_value):
            return True, ""
        return True, header_value
    return True, header_value if has_header else query_value


def verify_session_binding(
    connection: object,
    *,
    bound_device_id: str | None,
    bound_session_id: str | None,
) -> None:
    has_device, claimed_device = claimed_identifier(
        connection, DEVICE_ID_HEADER, "device_id"
    )
    if has_device:
        if (
            not isinstance(claimed_device, str)
            or not claimed_device
            or bound_device_id is None
            or not hmac.compare_digest(claimed_device, bound_device_id)
        ):
            raise SessionBindingError(
                "identity_mismatch",
                "Device identity does not match authenticated session",
            )
    has_session, claimed_session = claimed_identifier(
        connection, SESSION_ID_HEADER, "session_id"
    )
    if has_session:
        if (
            not isinstance(claimed_session, str)
            or not claimed_session
            or bound_session_id is None
            or not hmac.compare_digest(claimed_session, bound_session_id)
        ):
            raise SessionBindingError(
                "session_mismatch",
                "Session identifier does not match authenticated session",
            )


def verify_frame_binding(
    message: dict,
    *,
    bound_device_id: str | None,
    bound_session_id: str | None,
) -> tuple[str, str] | None:
    if "device_id" in message and message["device_id"] is not None:
        claimed_device = message["device_id"]
        if (
            not isinstance(claimed_device, str)
            or not claimed_device
            or bound_device_id is None
            or not hmac.compare_digest(claimed_device, bound_device_id)
        ):
            return (
                "identity_mismatch",
                "Device identity does not match authenticated session",
            )
    if "session_id" in message and message["session_id"] is not None:
        claimed_session = message["session_id"]
        if (
            not isinstance(claimed_session, str)
            or not claimed_session
            or bound_session_id is None
            or not hmac.compare_digest(claimed_session, bound_session_id)
        ):
            return (
                "session_mismatch",
                "Session identifier does not match authenticated session",
            )
    return None


@dataclass(frozen=True)
class Principal:
    kind: Literal["device", "bench", "owner"]
    device_id: str | None = None


class Devices:
    def __init__(
        self,
        store: Store,
        clock: Callable[[], float] = time.time,
        bench_token: str = "",
    ) -> None:
        self.store = store
        self.clock = clock
        self.bench_token = bench_token

    @classmethod
    def from_environment(cls) -> "Devices":
        return cls(
            open_store(os.getenv("SLATE_DEVICES", "memory")),
            bench_token=os.getenv("SLATE_DEVICE_TOKEN", ""),
        )

    async def invite(self, seconds: int = INVITE_SECONDS) -> str:
        code = secrets.token_urlsafe(32)
        await self.store.put(
            f"invite:{digest(code)}",
            {"created_at": self.clock(), "expires_at": self.clock() + seconds},
        )
        logger.info("slate.devices: owner invite created")
        return code

    async def sign_in(self, invite: str) -> str:
        if not 20 <= len(invite) <= 128:
            raise DeviceError(400, "That setup link is not valid")
        key = digest(invite)
        record = await self.store.get(f"invite:{key}")
        if record is None:
            raise DeviceError(404, "That setup link is not valid")
        if record["expires_at"] < self.clock():
            raise DeviceError(410, "That setup link expired; make a new one")
        if not await self.store.put_new(f"invite-used:{key}", {"at": self.clock()}):
            raise DeviceError(410, "That setup link was already used")
        session = secrets.token_urlsafe(32)
        await self.store.put(
            f"owner:{digest(session)}",
            {"created_at": self.clock(), "expires_at": self.clock() + SESSION_SECONDS},
        )
        logger.info("slate.devices: owner signed in with a setup link")
        return session

    async def owner_session(self, session: str | None) -> dict | None:
        if not session or len(session) > 128:
            return None
        record = await self.store.get(f"owner:{digest(session)}")
        if (
            record is None
            or record.get("signed_out_at")
            or record.get("expires_at", 0) <= self.clock()
        ):
            return None
        return record

    async def owner(self, session: str | None) -> bool:
        return await self.owner_session(session) is not None

    async def owner_username(self, session: str | None) -> str | None:
        record = await self.owner_session(session)
        if record is None:
            return None
        username = record.get("username")
        return username if isinstance(username, str) and username else None

    async def set_account(self, username: str, password: str) -> str:
        normalized = normalize_username(username)
        validate_password(password)
        salt = secrets.token_bytes(16)
        derived = await asyncio.to_thread(hash_password, password, salt)
        await self.store.put(
            f"account:{normalized}",
            {
                "username": normalized,
                "salt": salt.hex(),
                "hash": derived,
                "updated_at": self.clock(),
            },
        )
        logger.info("slate.devices: account credentials saved for %s", normalized)
        return normalized

    async def list_accounts(self) -> list[str]:
        found = []
        for key, record in await self.store.items("account:"):
            username = record.get("username") if isinstance(record, dict) else None
            found.append(
                username
                if isinstance(username, str) and username
                else key.removeprefix("account:")
            )
        return sorted(found)

    async def sign_in_password(self, username: str, password: str) -> str:
        normalized = username.strip().lower()
        record = (
            await self.store.get(f"account:{normalized}")
            if USERNAME.fullmatch(normalized)
            else None
        )
        if not password or len(password) > PASSWORD_MAX or record is None:
            await asyncio.to_thread(
                hash_password,
                password if len(password) <= PASSWORD_MAX else "",
                DUMMY_SALT,
            )
            raise DeviceError(401, "Incorrect username or password")
        try:
            salt = bytes.fromhex(record["salt"])
            expected = record["hash"]
        except (KeyError, TypeError, ValueError) as error:
            await asyncio.to_thread(hash_password, password, DUMMY_SALT)
            raise DeviceError(401, "Incorrect username or password") from error
        actual = await asyncio.to_thread(hash_password, password, salt)
        if not isinstance(expected, str) or not hmac.compare_digest(actual, expected):
            raise DeviceError(401, "Incorrect username or password")
        session = secrets.token_urlsafe(32)
        await self.store.put(
            f"owner:{digest(session)}",
            {
                "username": normalized,
                "created_at": self.clock(),
                "expires_at": self.clock() + SESSION_SECONDS,
            },
        )
        logger.info("slate.devices: owner signed in with password for %s", normalized)
        return session

    async def sign_out(self, session: str) -> None:
        key = f"owner:{digest(session)}"
        record = await self.store.get(key)
        if record is not None:
            await self.store.put(key, {**record, "signed_out_at": self.clock()})

    async def register(
        self, verifier: str, hardware_id: str, name: str, replace: bool = False
    ) -> str:
        if not VERIFIER.fullmatch(verifier):
            raise DeviceError(400, "That Slate sent a malformed link")
        if not HARDWARE_ID.fullmatch(hardware_id):
            raise DeviceError(400, "That Slate sent a malformed hardware id")
        if not NAME.fullmatch(name):
            raise DeviceError(400, "Names are 1 to 32 plain characters")
        mapping = await self.store.get(f"token:{verifier}")
        if mapping is not None:
            if mapping.get("revoked"):
                raise DeviceError(409, "That link was removed; link Slate again")
            return mapping["device_id"]
        owned = await self.store.get(f"hardware:{hardware_id}")
        record = None
        if owned is not None:
            record = await self.store.get(f"device:{owned['device_id']}")
            if record is not None and record.get("revoked_at"):
                record = None
        if record is not None and not replace:
            raise DeviceError(409, "already_linked")
        device_id = owned["device_id"] if record is not None else secrets.token_hex(8)
        if not await self.store.put_new(f"token:{verifier}", {"device_id": device_id}):
            return (await self.store.get(f"token:{verifier}"))["device_id"]
        if record is not None:
            await self.store.put(
                f"token:{record['verifier']}", {"device_id": device_id, "revoked": True}
            )
            await self.store.put(
                f"device:{device_id}",
                {**record, "verifier": verifier, "linked_at": self.clock()},
            )
            logger.info("slate.devices: %s linked again with a new token", device_id)
        else:
            await self.store.put(
                f"device:{device_id}",
                {
                    "name": name,
                    "hardware_id": hardware_id,
                    "verifier": verifier,
                    "created_at": self.clock(),
                    "linked_at": self.clock(),
                },
            )
            await self.store.put(f"hardware:{hardware_id}", {"device_id": device_id})
            logger.info("slate.devices: %s linked as %s", name, device_id)
        return device_id

    async def device(self, device_id: str) -> dict | None:
        if not DEVICE_ID.fullmatch(device_id):
            return None
        record = await self.store.get(f"device:{device_id}")
        if record is None or record.get("revoked_at"):
            return None
        return public(device_id, record)

    async def verifier(self, device_id: str) -> str | None:
        record = await self.store.get(f"device:{device_id}")
        return None if record is None else record.get("verifier")

    async def list(self) -> list[dict]:
        found = []
        for key, record in await self.store.items("device:"):
            if record.get("revoked_at"):
                continue
            found.append(public(key.removeprefix("device:"), record))
        return sorted(found, key=lambda device: device["created_at"])

    async def rename(self, device_id: str, name: str) -> dict:
        if not NAME.fullmatch(name):
            raise DeviceError(400, "Names are 1 to 32 plain characters")
        key = f"device:{device_id}"
        record = await self.store.get(key) if DEVICE_ID.fullmatch(device_id) else None
        if record is None or record.get("revoked_at"):
            raise DeviceError(404, "No such Slate")
        record = {**record, "name": name}
        await self.store.put(key, record)
        return public(device_id, record)

    async def set_home(self, device_id: str, place: Place) -> dict:
        key = f"device:{device_id}"
        record = await self.store.get(key) if DEVICE_ID.fullmatch(device_id) else None
        if record is None or record.get("revoked_at"):
            raise DeviceError(404, "No such Slate")
        record = {**record, "home": place.model_dump(), "home_at": self.clock()}
        await self.store.put(key, record)
        logger.info(
            "slate.devices: %s home set to %s (%s)",
            device_id,
            place.label,
            place.time_zone,
        )
        return public(device_id, record)

    async def set_bench_home(self, place: Place) -> dict:
        await self.store.put(
            BENCH_HOME, {"home": place.model_dump(), "home_at": self.clock()}
        )
        logger.info(
            "slate.devices: operator Slate home set to %s (%s)",
            place.label,
            place.time_zone,
        )
        return {"home": place.model_dump()}

    async def bench_home(self) -> Place | None:
        record = await self.store.get(BENCH_HOME)
        return stored(record.get("home")) if record else None

    async def home(self, device_id: str | None) -> Place | None:
        if device_id is None:
            return await self.bench_home() or await self.latest_home()
        if not DEVICE_ID.fullmatch(device_id):
            return None
        record = await self.store.get(f"device:{device_id}")
        if record is None or record.get("revoked_at"):
            return None
        return stored(record.get("home"))

    async def latest_home(self) -> Place | None:
        homes = [
            record
            for _, record in await self.store.items("device:")
            if not record.get("revoked_at") and record.get("home")
        ]
        homes.sort(key=lambda record: record.get("last_seen_at") or 0, reverse=True)
        for record in homes:
            if (place := stored(record["home"])) is not None:
                return place
        return None

    async def revoke(self, device_id: str) -> None:
        key = f"device:{device_id}"
        record = await self.store.get(key) if DEVICE_ID.fullmatch(device_id) else None
        if record is None or record.get("revoked_at"):
            raise DeviceError(404, "No such Slate")
        await self.store.put(
            f"token:{record['verifier']}", {"device_id": device_id, "revoked": True}
        )
        await self.store.put(key, {**record, "revoked_at": self.clock()})
        logger.info("slate.devices: %s revoked", device_id)

    async def seen(self, device_id: str) -> None:
        key = f"device:{device_id}"
        record = await self.store.get(key)
        if record is not None and not record.get("revoked_at"):
            await self.store.put(key, {**record, "last_seen_at": self.clock()})

    async def revoked(self, token: str) -> bool:
        if not token or len(token) > 256:
            return False
        mapping = await self.store.get(f"token:{digest(token)}")
        if mapping is None:
            return False
        if mapping.get("revoked"):
            return True
        device = await self.store.get(f"device:{mapping['device_id']}")
        return device is None or bool(device.get("revoked_at"))

    async def authenticate(self, token: str) -> Principal | None:
        if not token or len(token) > 256:
            return None
        if self.bench_token and hmac.compare_digest(
            token.encode(), self.bench_token.encode()
        ):
            return Principal("bench")
        mapping = await self.store.get(f"token:{digest(token)}")
        if mapping is None or mapping.get("revoked"):
            return None
        device = await self.store.get(f"device:{mapping['device_id']}")
        if device is None or device.get("revoked_at"):
            return None
        return Principal("device", mapping["device_id"])

    async def create_claim(
        self, seconds: int = CLAIM_SECONDS
    ) -> tuple[str, str, float]:
        claim_id = secrets.token_hex(8)
        code = secrets.token_urlsafe(24)
        now = self.clock()
        expires_at = now + seconds
        code_hash = digest(code)
        await self.store.put(
            f"claim:{claim_id}",
            {
                "status": "pending",
                "created_at": now,
                "expires_at": expires_at,
                "code_hash": code_hash,
            },
        )
        await self.store.put(
            f"claim-code:{code_hash}",
            {"claim_id": claim_id, "expires_at": expires_at},
        )
        logger.info("slate.devices: setup claim %s created", claim_id)
        return claim_id, code, expires_at

    async def claim_status(self, claim_id: str) -> dict | None:
        if not CLAIM_ID.fullmatch(claim_id):
            return None
        record = await self.store.get(f"claim:{claim_id}")
        if record is None:
            return None
        status = record["status"]
        if (
            status in ("pending", "needs_replace")
            and record["expires_at"] < self.clock()
        ):
            status = "expired"
        out: dict = {
            "id": claim_id,
            "status": status,
            "expires_at": record["expires_at"],
        }
        if record.get("device_id"):
            out["device_id"] = record["device_id"]
        if record.get("hardware_id"):
            out["hardware_id"] = record["hardware_id"]
        if record.get("name"):
            out["name"] = record["name"]
        return out

    async def redeem_claim(
        self, code: str, verifier: str, hardware_id: str, name: str
    ) -> dict:
        if not 16 <= len(code) <= 128:
            raise DeviceError(400, "That setup code is not valid")
        if not VERIFIER.fullmatch(verifier):
            raise DeviceError(400, "That Slate sent a malformed link")
        if not HARDWARE_ID.fullmatch(hardware_id):
            raise DeviceError(400, "That Slate sent a malformed hardware id")
        if not NAME.fullmatch(name):
            raise DeviceError(400, "Names are 1 to 32 plain characters")
        code_hash = digest(code)
        lookup = await self.store.get(f"claim-code:{code_hash}")
        if lookup is None:
            raise DeviceError(404, "That setup code is not valid")
        claim_id = lookup["claim_id"]
        record = await self.store.get(f"claim:{claim_id}")
        if record is None:
            raise DeviceError(404, "That setup code is not valid")
        if record["status"] == "cancelled":
            raise DeviceError(410, "That setup code was cancelled")
        if record["expires_at"] < self.clock():
            raise DeviceError(410, "That setup code expired; make a new one")
        if not await self.store.put_new(
            f"claim-used:{code_hash}", {"at": self.clock(), "claim_id": claim_id}
        ):
            raise DeviceError(410, "That setup code was already used")
        try:
            device_id = await self.register(verifier, hardware_id, name, replace=False)
        except DeviceError as error:
            if error.status == 409 and str(error) == "already_linked":
                await self.store.put(
                    f"claim:{claim_id}",
                    {
                        **record,
                        "status": "needs_replace",
                        "verifier": verifier,
                        "hardware_id": hardware_id,
                        "name": name,
                    },
                )
                logger.info(
                    "slate.devices: setup claim %s waiting for relink confirmation",
                    claim_id,
                )
                return {"status": "needs_replace"}
            raise
        await self.store.put(
            f"claim:{claim_id}",
            {
                **record,
                "status": "claimed",
                "device_id": device_id,
                "hardware_id": hardware_id,
                "name": name,
            },
        )
        logger.info("slate.devices: setup claim %s linked %s", claim_id, device_id)
        return {"status": "claimed", "device_id": device_id}

    async def confirm_claim(self, claim_id: str) -> str:
        if not CLAIM_ID.fullmatch(claim_id):
            raise DeviceError(404, "No such setup code")
        record = await self.store.get(f"claim:{claim_id}")
        if record is None:
            raise DeviceError(404, "No such setup code")
        if record["status"] == "claimed" and record.get("device_id"):
            return record["device_id"]
        if record["status"] != "needs_replace":
            raise DeviceError(409, "That setup code is not waiting for confirmation")
        if record["expires_at"] < self.clock():
            raise DeviceError(410, "That setup code expired; make a new one")
        device_id = await self.register(
            record["verifier"], record["hardware_id"], record["name"], replace=True
        )
        updated = {key: value for key, value in record.items() if key != "verifier"}
        updated["status"] = "claimed"
        updated["device_id"] = device_id
        await self.store.put(f"claim:{claim_id}", updated)
        logger.info(
            "slate.devices: setup claim %s confirmed relink %s", claim_id, device_id
        )
        return device_id

    async def cancel_claim(self, claim_id: str) -> None:
        if not CLAIM_ID.fullmatch(claim_id):
            raise DeviceError(404, "No such setup code")
        record = await self.store.get(f"claim:{claim_id}")
        if record is None:
            raise DeviceError(404, "No such setup code")
        if record["status"] in ("pending", "needs_replace"):
            updated = {key: value for key, value in record.items() if key != "verifier"}
            updated["status"] = "cancelled"
            await self.store.put(f"claim:{claim_id}", updated)
            logger.info("slate.devices: setup claim %s cancelled", claim_id)
