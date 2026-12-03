import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Protocol

import modal

logger = logging.getLogger("slate.tasks.store")


class Store(Protocol):
    async def get(self, key: str) -> dict | None: ...

    async def put(self, key: str, value: dict) -> None: ...

    async def put_new(self, key: str, value: dict) -> bool: ...

    async def items(self, prefix: str) -> list[tuple[str, dict]]: ...

    async def fresh(self, prefix: str) -> list[tuple[str, dict]]: ...


class MemoryStore:
    def __init__(self) -> None:
        self.data: dict[str, dict] = {}

    async def get(self, key: str) -> dict | None:
        value = self.data.get(key)
        return json.loads(json.dumps(value)) if value is not None else None

    async def put(self, key: str, value: dict) -> None:
        self.data[key] = json.loads(json.dumps(value))

    async def put_new(self, key: str, value: dict) -> bool:
        if key in self.data:
            return False
        await self.put(key, value)
        return True

    async def items(self, prefix: str) -> list[tuple[str, dict]]:
        return [
            (key, json.loads(json.dumps(value)))
            for key, value in sorted(self.data.items())
            if key.startswith(prefix)
        ]

    async def fresh(self, prefix: str) -> list[tuple[str, dict]]:
        return await self.items(prefix)


class FileStore(MemoryStore):
    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = path
        if path.exists():
            self.data = json.loads(path.read_text())

    async def put(self, key: str, value: dict) -> None:
        await super().put(key, value)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        pending = self.path.with_suffix(".pending")
        pending.write_text(json.dumps(self.data, indent=1))
        pending.replace(self.path)


class ModalStore:
    def __init__(self, name: str) -> None:
        self.name = name
        self.dict = modal.Dict.from_name(name, create_if_missing=True)

    async def get(self, key: str) -> dict | None:
        return await self.dict.get.aio(key)

    async def put(self, key: str, value: dict) -> None:
        await self.dict.put.aio(key, value)

    async def put_new(self, key: str, value: dict) -> bool:
        return await self.dict.put.aio(key, value, skip_if_exists=True)

    async def items(self, prefix: str) -> list[tuple[str, dict]]:
        found: list[tuple[str, Any]] = []
        async for key, value in self.dict.items.aio():
            if isinstance(key, str) and key.startswith(prefix):
                found.append((key, value))
        return sorted(found)

    async def fresh(self, prefix: str) -> list[tuple[str, dict]]:
        return await self.items(prefix)


class RetryingStore:
    def __init__(self, inner: Store, attempts: int = 4) -> None:
        self.inner = inner
        self.attempts = attempts

    async def call(self, name: str, *args: Any) -> Any:
        for attempt in range(self.attempts):
            try:
                return await getattr(self.inner, name)(*args)
            except (OSError, TimeoutError, modal.exception.Error) as error:
                if attempt == self.attempts - 1:
                    logger.error(
                        "slate.tasks.store: %s failed after %d tries: %r",
                        name,
                        self.attempts,
                        error,
                    )
                    raise
                logger.warning(
                    "slate.tasks.store: %s failed, retrying: %r", name, error
                )
                await asyncio.sleep(0.2 * 2**attempt)
        raise AssertionError("unreachable")

    async def get(self, key: str) -> dict | None:
        return await self.call("get", key)

    async def put(self, key: str, value: dict) -> None:
        await self.call("put", key, value)

    async def put_new(self, key: str, value: dict) -> bool:
        return await self.call("put_new", key, value)

    async def items(self, prefix: str) -> list[tuple[str, dict]]:
        return await self.call("items", prefix)

    async def fresh(self, prefix: str) -> list[tuple[str, dict]]:
        return await self.call("items", prefix)


class CachedStore:
    def __init__(self, inner: Store, fresh_seconds: float = 10.0) -> None:
        self.inner = inner
        self.fresh_seconds = fresh_seconds
        self.snapshot: dict[str, dict] = {}
        self.loaded_at = float("-inf")
        self.lock = asyncio.Lock()
        self.during: dict[str, dict] | None = None

    async def refresh(self) -> None:
        async with self.lock:
            if time.monotonic() - self.loaded_at < self.fresh_seconds:
                return
            self.during = {}
            try:
                scanned = dict(await self.inner.items(""))
                self.snapshot = scanned | self.during
                self.loaded_at = time.monotonic()
            finally:
                self.during = None

    def remember(self, key: str, value: dict) -> None:
        copy = json.loads(json.dumps(value))
        self.snapshot[key] = copy
        if self.during is not None:
            self.during[key] = copy

    async def get(self, key: str) -> dict | None:
        value = await self.inner.get(key)
        if value is not None:
            self.remember(key, value)
        return value

    async def put(self, key: str, value: dict) -> None:
        await self.inner.put(key, value)
        self.remember(key, value)

    async def put_new(self, key: str, value: dict) -> bool:
        stored = await self.inner.put_new(key, value)
        if stored:
            self.remember(key, value)
        return stored

    async def fresh(self, prefix: str) -> list[tuple[str, dict]]:
        found = await self.inner.fresh(prefix)
        for key, value in found:
            self.remember(key, value)
        return found

    async def items(self, prefix: str) -> list[tuple[str, dict]]:
        await self.refresh()
        return [
            (key, json.loads(json.dumps(value)))
            for key, value in sorted(self.snapshot.items())
            if key.startswith(prefix)
        ]


def open_audit_store(spec: str | None = None) -> Store:
    spec = spec or os.getenv("SLATE_LEDGER", "memory")
    kind, _, where = spec.partition(":")
    if kind == "modal" and where:
        logger.info("slate.tasks.store: guard audit in Modal Dict %s-audit", where)
        return RetryingStore(ModalStore(f"{where}-audit"))
    if kind == "file" and where:
        path = Path(where)
        return FileStore(path.with_name(f"{path.stem}-audit{path.suffix}"))
    if kind == "memory":
        return MemoryStore()
    raise ValueError(f"Unknown SLATE_LEDGER: {spec}")


def open_store(spec: str | None = None) -> Store:
    spec = spec or os.getenv("SLATE_LEDGER", "memory")
    kind, _, where = spec.partition(":")
    if kind == "modal" and where:
        logger.info("slate.tasks.store: ledger in Modal Dict %s", where)
        return CachedStore(RetryingStore(ModalStore(where)))
    if kind == "file" and where:
        logger.info("slate.tasks.store: ledger in file %s", where)
        return FileStore(Path(where))
    if kind == "memory":
        logger.warning("slate.tasks.store: ledger in memory; it will not survive")
        return MemoryStore()
    raise ValueError(f"Unknown SLATE_LEDGER: {spec}")
