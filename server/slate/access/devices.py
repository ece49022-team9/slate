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

from slate.tasks.store import Store, open_store

logger = logging.getLogger("slate.devices")

INVITE_SECONDS = 60 * 60
SESSION_SECONDS = 180 * 86400
VERIFIER = re.compile(r"[0-9a-f]{64}")
HARDWARE_ID = re.compile(r"[0-9a-f]{12}")
DEVICE_ID = re.compile(r"[0-9a-f]{16}")
NAME = re.compile(r"[ -~]{1,32}")
OWNER_COOKIE = "slate_owner"


def digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def public(device_id: str, record: dict) -> dict:
    return {
        "id": device_id,
        "name": record["name"],
        "hardware_id": record["hardware_id"],
        "created_at": record["created_at"],
        "linked_at": record["linked_at"],
        "last_seen_at": record.get("last_seen_at"),
    }


class DeviceError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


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

    async def owner(self, session: str | None) -> bool:
        if not session or len(session) > 128:
            return False
        record = await self.store.get(f"owner:{digest(session)}")
        return (
            record is not None
            and not record.get("signed_out_at")
            and record.get("expires_at", 0) > self.clock()
        )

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
