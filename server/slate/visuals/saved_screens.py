import logging
import os
import re
import threading
from collections import OrderedDict
from pathlib import Path
from uuid import uuid4

from slate.visuals.preview import screen_png

logger = logging.getLogger("slate.visuals.saved_screens")
KEPT = 50
SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def valid_id(record_id: str) -> bool:
    return isinstance(record_id, str) and bool(SAFE_ID.fullmatch(record_id))


def resolve_directory(
    screens_spec: str | None = None,
    ledger_spec: str | None = None,
    devices_spec: str | None = None,
) -> Path | None:
    spec = (
        screens_spec if screens_spec is not None else os.getenv("SLATE_SCREENS", "")
    ).strip()
    if spec:
        if spec == "memory":
            return None
        kind, sep, where = spec.partition(":")
        if sep and kind == "file" and where:
            return Path(where)
        if not sep:
            return Path(spec)
        raise ValueError(f"Unknown SLATE_SCREENS: {spec}")
    for env_spec in (
        ledger_spec if ledger_spec is not None else os.getenv("SLATE_LEDGER", ""),
        devices_spec if devices_spec is not None else os.getenv("SLATE_DEVICES", ""),
    ):
        kind, _, where = env_spec.strip().partition(":")
        if kind == "file" and where:
            return Path(where).parent / "screens"
    return None


class SavedScreens:
    def __init__(self, directory: Path | None = None, limit: int = KEPT) -> None:
        self.directory = directory.resolve() if directory is not None else None
        self.limit = max(1, limit)
        self.items: OrderedDict[str, bytes] = OrderedDict()
        self.lock = threading.Lock()

    @classmethod
    def from_environment(cls, limit: int = KEPT) -> "SavedScreens":
        directory = resolve_directory()
        if directory is not None:
            logger.info("slate.visuals.saved_screens: storing screens in %s", directory)
        return cls(directory=directory, limit=limit)

    @classmethod
    def in_memory(cls, limit: int = KEPT) -> "SavedScreens":
        return cls(directory=None, limit=limit)

    def path_for(self, record_id: str) -> Path | None:
        if self.directory is None or not valid_id(record_id):
            return None
        target = self.directory / f"{record_id}.png"
        if target.parent != self.directory:
            return None
        return target

    def save(self, record_id: str, png: bytes) -> bool:
        if not valid_id(record_id):
            logger.warning(
                "slate.visuals.saved_screens: refused invalid id %r", record_id
            )
            return False
        if not isinstance(png, (bytes, bytearray)) or not bytes(png).startswith(
            PNG_MAGIC
        ):
            logger.warning(
                "slate.visuals.saved_screens: refused non-PNG payload for %s", record_id
            )
            return False
        payload = bytes(png)
        with self.lock:
            if self.directory is None:
                self.items[record_id] = payload
                self.items.move_to_end(record_id)
                while len(self.items) > self.limit:
                    self.items.popitem(last=False)
                return True
            target = self.path_for(record_id)
            if target is None:
                return False
            self.directory.mkdir(parents=True, exist_ok=True)
            pending = self.directory / f".{record_id}.{uuid4().hex[:8]}.tmp"
            try:
                pending.write_bytes(payload)
                pending.replace(target)
            except OSError as error:
                logger.error(
                    "slate.visuals.saved_screens: could not write %s: %r", target, error
                )
                try:
                    pending.unlink(missing_ok=True)
                except OSError:
                    pass
                return False
            self.prune_locked()
            return True

    def prune_locked(self) -> None:
        if self.directory is None or not self.directory.is_dir():
            return
        entries: list[tuple[int, str, Path]] = []
        for path in self.directory.glob("*.png"):
            try:
                stat = path.stat()
            except OSError:
                continue
            entries.append((stat.st_mtime_ns, path.name, path))
        if len(entries) <= self.limit:
            return
        entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
        for _, _, stale in entries[self.limit :]:
            try:
                stale.unlink(missing_ok=True)
            except OSError as error:
                logger.warning(
                    "slate.visuals.saved_screens: could not prune %s: %r", stale, error
                )

    def save_card(
        self, record_id: str, card: dict, blob: bytes | None = None
    ) -> bool:
        if not valid_id(record_id):
            return False
        png = screen_png(card, blob)
        if png is None:
            return False
        return self.save(record_id, png)

    def copy(self, source_id: str, target_id: str) -> bool:
        png = self.load(source_id)
        if png is None:
            return False
        return self.save(target_id, png)

    def has(self, record_id: str) -> bool:
        if not valid_id(record_id):
            return False
        with self.lock:
            if self.directory is None:
                return record_id in self.items
            target = self.path_for(record_id)
            return target is not None and target.is_file()

    def load(self, record_id: str) -> bytes | None:
        if not valid_id(record_id):
            return None
        with self.lock:
            if self.directory is None:
                return self.items.get(record_id)
            target = self.path_for(record_id)
            if target is None or not target.is_file():
                return None
            try:
                return target.read_bytes()
            except OSError as error:
                logger.warning(
                    "slate.visuals.saved_screens: could not read %s: %r", target, error
                )
                return None
