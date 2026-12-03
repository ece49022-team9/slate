import contextlib
import fcntl
import hashlib
import json
import os
import random
import re
import sqlite3
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

INDEX_FILE = "MEMORY.md"
INDEX_HEADING = "## Index"
META_DIR = ".slate"
DREAMS_FILE = "dreams.jsonl"
USAGE_FILE = "usage.json"
MIGRATED_FILE = "migrated.json"
CONVERSATIONS_DIR = "conversations"
LOCK_FILE = "write.lock"
USAGE_LOCK_FILE = "usage.lock"
HERMES_ENTRY_DELIMITER = "\n§\n"

WIKILINK_RE = re.compile(r"\[\[([^\[\]]+)\]\]")
BULLET_RE = re.compile(r"^\s*[-*]\s+(.*)$")
META_BLOCK_RE = re.compile(r"^(.*?)\s*\[([^\[\]]+)\]\s*$")
SAFE_SEGMENT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9'_/-]*")

STOPWORDS = frozenset(
    {
        "a",
        "about",
        "after",
        "all",
        "am",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "been",
        "before",
        "being",
        "but",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "doing",
        "for",
        "from",
        "had",
        "has",
        "have",
        "he",
        "her",
        "here",
        "him",
        "his",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "just",
        "me",
        "more",
        "my",
        "no",
        "not",
        "now",
        "of",
        "on",
        "or",
        "our",
        "out",
        "please",
        "remember",
        "said",
        "say",
        "she",
        "should",
        "so",
        "some",
        "tell",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "to",
        "too",
        "up",
        "us",
        "very",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
    }
)

_PROCESS_LOCKS: dict[str, threading.RLock] = {}
_PROCESS_LOCKS_GUARD = threading.Lock()


def _lock_for(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PROCESS_LOCKS[key] = lock
        return lock


class MemoryError(ValueError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class RevisionConflictError(MemoryError):
    def __init__(self, expected: str, actual: str) -> None:
        super().__init__(
            f"Memory changed concurrently (expected {expected[:8]}, "
            f"current {actual[:8]})",
            status=409,
        )
        self.expected = expected
        self.actual = actual


@dataclass
class MemoryEntry:
    text: str
    source: str = ""
    added: str = ""
    explicit: bool = False
    meta: dict[str, str] = field(default_factory=dict)

    def format(self) -> str:
        clean = " ".join(self.text.strip().split())
        parts: list[str] = []
        if self.source:
            parts.append(f"source: {self.source}")
        if self.added:
            parts.append(f"added: {self.added}")
        if self.explicit:
            parts.append("explicit: true")
        for key, value in sorted(self.meta.items()):
            if key in ("source", "added", "explicit") or not value:
                continue
            parts.append(f"{key}: {value}")
        if parts:
            return f"- {clean} [{'; '.join(parts)}]"
        return f"- {clean}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "source": self.source,
            "added": self.added,
            "explicit": self.explicit,
            "meta": dict(self.meta),
        }


def parse_entry(line: str) -> MemoryEntry | None:
    match = BULLET_RE.match(line)
    if not match:
        return None
    body = match.group(1).strip()
    if not body:
        return None
    source = ""
    added = ""
    explicit = False
    meta: dict[str, str] = {}
    meta_match = META_BLOCK_RE.match(body)
    if meta_match:
        candidate_text = meta_match.group(1).strip()
        raw_meta = meta_match.group(2).strip()
        pairs = [segment.strip() for segment in raw_meta.split(";") if segment.strip()]
        parsed_pairs: dict[str, str] = {}
        valid = bool(pairs)
        for pair in pairs:
            if ":" not in pair:
                valid = False
                break
            key, _, val = pair.partition(":")
            key = key.strip().lower()
            val = val.strip()
            if not key or not val or not re.fullmatch(r"[a-z0-9_-]+", key):
                valid = False
                break
            parsed_pairs[key] = val
        if valid and candidate_text:
            body = candidate_text
            source = parsed_pairs.pop("source", "")
            added = parsed_pairs.pop("added", "")
            explicit = parsed_pairs.pop("explicit", "").lower() == "true"
            meta = parsed_pairs
    return MemoryEntry(
        text=body,
        source=source,
        added=added,
        explicit=explicit,
        meta=meta,
    )


def merge_sources(*sources: str) -> str:
    seen: list[str] = []
    for raw in sources:
        for item in raw.split(","):
            cleaned = item.strip()
            if cleaned and cleaned not in seen:
                seen.append(cleaned)
    return ", ".join(seen)


def canonical_text(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


def tokenize(text: str) -> list[str]:
    return [
        tok
        for tok in TOKEN_RE.findall(text.lower())
        if tok not in STOPWORDS and (tok.isdigit() or len(tok) >= 2)
    ]


def normalize_topic(raw: str, *, allow_index: bool = False) -> str:
    value = raw.strip().replace("\\", "/")
    if not value:
        raise MemoryError("Topic name cannot be empty")
    if value.upper() in ("MEMORY", "MEMORY.MD"):
        if allow_index:
            return INDEX_FILE
        raise MemoryError("Use MEMORY.md directly only where the index is allowed")
    if value.startswith("/") or value.startswith(".") or ".." in value.split("/"):
        raise MemoryError(f"Invalid topic path: {raw!r}")
    if value.lower().endswith(".md"):
        value = value[:-3]
    segments = [seg for seg in value.split("/") if seg]
    if not segments or len(segments) > 4:
        raise MemoryError(f"Invalid topic path: {raw!r}")
    normalized: list[str] = []
    for segment in segments:
        slug = re.sub(r"[^a-z0-9_-]+", "-", segment.lower()).strip("-_")
        if not slug or not SAFE_SEGMENT_RE.match(slug):
            raise MemoryError(f"Invalid topic segment {segment!r} in {raw!r}")
        if (
            slug in (".git", ".slate", "git", "slate")
            and len(normalized) == 0
            and segment.startswith(".")
        ):
            raise MemoryError(f"Reserved topic path: {raw!r}")
        normalized.append(slug)
    result = "/".join(normalized) + ".md"
    if result.upper() == INDEX_FILE:
        if allow_index:
            return INDEX_FILE
        raise MemoryError("Topic name conflicts with MEMORY.md")
    return result


def topic_slug(rel_path: str) -> str:
    if rel_path == INDEX_FILE:
        return "MEMORY"
    return rel_path[:-3] if rel_path.endswith(".md") else rel_path


def topic_title(rel_path: str, content: str = "") -> str:
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            heading = stripped[2:].strip()
            if heading:
                return heading
    if rel_path == INDEX_FILE:
        return "Memory"
    slug = topic_slug(rel_path)
    return " / ".join(
        part.replace("-", " ").replace("_", " ").title() for part in slug.split("/")
    )


def summary_for_index(rel_path: str, content: str) -> str:
    entries = parse_note_entries(content)
    if entries:
        first = entries[0].text
        if len(first) > 76:
            return first[:73].rstrip() + "..."
        return first
    return topic_title(rel_path, content)


def parse_note_entries(content: str) -> list[MemoryEntry]:
    entries: list[MemoryEntry] = []
    in_index = False
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.lower() == INDEX_HEADING.lower():
            in_index = True
            continue
        if in_index and stripped.startswith("## "):
            in_index = False
        if in_index:
            continue
        entry = parse_entry(line)
        if entry is not None:
            entries.append(entry)
    return entries


def split_index_document(content: str) -> tuple[str, list[MemoryEntry], list[str]]:
    header = "# Memory"
    entries: list[MemoryEntry] = []
    other_lines: list[str] = []
    in_index = False
    seen_header = False
    for line in content.splitlines():
        stripped = line.strip()
        if not seen_header and stripped.startswith("# "):
            header = stripped
            seen_header = True
            continue
        if stripped.lower() == INDEX_HEADING.lower():
            in_index = True
            continue
        if in_index:
            if stripped.startswith("## "):
                in_index = False
            else:
                continue
        entry = parse_entry(line)
        if entry is not None:
            entries.append(entry)
        elif stripped:
            other_lines.append(line)
    return header, entries, other_lines


def render_index_document(
    header: str,
    entries: list[MemoryEntry],
    topic_summaries: list[tuple[str, str]],
    extra_lines: list[str] | None = None,
) -> str:
    lines: list[str] = [header or "# Memory", ""]
    for entry in entries:
        lines.append(entry.format())
    for extra in extra_lines or []:
        if extra.strip():
            lines.append(extra)
    if entries or extra_lines:
        lines.append("")
    lines.append(INDEX_HEADING)
    for rel_path, summary in topic_summaries:
        slug = topic_slug(rel_path)
        clean_summary = " ".join(summary.replace("\n", " ").split())
        if clean_summary:
            lines.append(f"- [[{slug}]]: {clean_summary}")
        else:
            lines.append(f"- [[{slug}]]")
    lines.append("")
    return "\n".join(lines)


def render_topic_document(title: str, entries: list[MemoryEntry]) -> str:
    lines = [f"# {title}", ""]
    for entry in entries:
        lines.append(entry.format())
    lines.append("")
    return "\n".join(lines)


def default_drive_path() -> Path:
    configured = os.environ.get("SLATE_MEMORY_DRIVE", "").strip()
    if configured:
        return Path(configured)
    hermes_home = os.environ.get("SLATE_HERMES_HOME") or os.environ.get("HERMES_HOME")
    if hermes_home:
        return Path(hermes_home) / "slate-memory"
    return Path.cwd() / ".local/hermes-home/slate-memory"


def today_iso(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).strftime("%Y-%m-%d")


def now_iso(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).isoformat()


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{uuid4().hex}.tmp"
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


class MemoryDrive:
    def __init__(self, root: Path | str) -> None:
        self.root = Path(root).expanduser().resolve()
        self.meta_dir = self.root / META_DIR
        self._proc_lock = _lock_for(self.root)
        self._usage_lock = _lock_for(self.meta_dir / USAGE_FILE)
        self.ensure_initialized()

    @contextlib.contextmanager
    def _write_lock(self):
        self.meta_dir.mkdir(parents=True, exist_ok=True)
        lock_path = self.meta_dir / LOCK_FILE
        with self._proc_lock:
            with lock_path.open("a+") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    @contextlib.contextmanager
    def _usage_file_lock(self):
        self.meta_dir.mkdir(parents=True, exist_ok=True)
        lock_path = self.meta_dir / USAGE_LOCK_FILE
        with self._usage_lock:
            with lock_path.open("a+") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        env = dict(
            os.environ,
            GIT_AUTHOR_NAME="Slate Memory",
            GIT_AUTHOR_EMAIL="memory@slate.local",
            GIT_COMMITTER_NAME="Slate Memory",
            GIT_COMMITTER_EMAIL="memory@slate.local",
            GIT_TERMINAL_PROMPT="0",
        )
        return subprocess.run(
            ["git", *args],
            cwd=self.root,
            env=env,
            text=True,
            capture_output=True,
            check=check,
        )

    def _git_head(self) -> str:
        result = self._git("rev-parse", "HEAD", check=False)
        if result.returncode != 0:
            return ""
        return result.stdout.strip()

    def ensure_initialized(self) -> None:
        with self._write_lock():
            self.root.mkdir(parents=True, exist_ok=True)
            self.meta_dir.mkdir(parents=True, exist_ok=True)
            (self.meta_dir / CONVERSATIONS_DIR).mkdir(parents=True, exist_ok=True)
            if not (self.root / ".git").exists():
                init = self._git("init", "-b", "main", check=False)
                if init.returncode != 0:
                    self._git("init")
                    self._git("symbolic-ref", "HEAD", "refs/heads/main", check=False)
                self._git("config", "user.name", "Slate Memory")
                self._git("config", "user.email", "memory@slate.local")
            gitignore = self.root / ".gitignore"
            desired_ignore = f"{META_DIR}/\n"
            changed: list[str] = []
            if (
                not gitignore.exists()
                or gitignore.read_text(encoding="utf-8") != desired_ignore
            ):
                _atomic_write(gitignore, desired_ignore)
                changed.append(".gitignore")
            index_path = self.root / INDEX_FILE
            if not index_path.exists():
                _atomic_write(index_path, render_index_document("# Memory", [], []))
                changed.append(INDEX_FILE)
            if changed or not self._git_head():
                self._git("add", "--", ".gitignore", INDEX_FILE)
                status = self._git("diff", "--cached", "--quiet", check=False)
                if status.returncode != 0 or not self._git_head():
                    self._git("commit", "-m", "Initialize memory drive")

    def revision(self) -> str:
        with self._write_lock():
            return self._git_head()

    def _assert_revision(self, expected_revision: str | None) -> str:
        current = self._git_head()
        if expected_revision is not None and expected_revision != current:
            raise RevisionConflictError(expected_revision, current)
        return current

    def _topic_files_unlocked(self) -> list[str]:
        found: list[str] = []
        for path in sorted(self.root.rglob("*.md")):
            rel = path.relative_to(self.root).as_posix()
            if rel == INDEX_FILE:
                continue
            parts = path.relative_to(self.root).parts
            if any(part.startswith(".") for part in parts):
                continue
            found.append(rel)
        return found

    def _rebuild_index_unlocked(self) -> None:
        index_path = self.root / INDEX_FILE
        raw = (
            index_path.read_text(encoding="utf-8")
            if index_path.exists()
            else "# Memory\n\n## Index\n"
        )
        header, entries, extra_lines = split_index_document(raw)
        topic_summaries: list[tuple[str, str]] = []
        for rel in self._topic_files_unlocked():
            content = (self.root / rel).read_text(encoding="utf-8")
            topic_summaries.append((rel, summary_for_index(rel, content)))
        updated = render_index_document(header, entries, topic_summaries, extra_lines)
        if not index_path.exists() or index_path.read_text(encoding="utf-8") != updated:
            _atomic_write(index_path, updated)

    def _commit_unlocked(self, paths: list[str], message: str) -> str:
        for rel in paths:
            full = self.root / rel
            if full.exists():
                self._git("add", "--", rel)
            else:
                self._git("rm", "-f", "--ignore-unmatch", "--", rel)
        diff = self._git("diff", "--cached", "--quiet", check=False)
        if diff.returncode != 0:
            self._git("commit", "-m", message)
        return self._git_head()

    def _cleanup_empty_parents_unlocked(self, path: Path) -> None:
        parent = path.parent
        while parent != self.root and parent.is_dir():
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent

    def transact(
        self,
        fn: Callable[[str], Any],
        *,
        max_retries: int = 32,
    ) -> Any:
        for attempt in range(max_retries):
            rev = self.revision()
            try:
                return fn(rev)
            except RevisionConflictError:
                if attempt + 1 >= max_retries:
                    raise
                time.sleep(min(0.08, 0.003 * (attempt + 1)) + random.uniform(0.0, 0.01))
        raise AssertionError("Memory transaction retries exhausted")

    def _load_usage(self) -> dict[str, dict[str, Any]]:
        path = self.meta_dir / USAGE_FILE
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _record_usage(self, topics: list[str], *, field_name: str = "reads") -> None:
        if not topics:
            return
        stamp = now_iso()
        with self._usage_file_lock():
            usage = self._load_usage()
            for rel in topics:
                slug = topic_slug(rel)
                item = usage.setdefault(
                    slug, {"reads": 0, "hits": 0, "last_used_at": None}
                )
                item[field_name] = int(item.get(field_name, 0)) + 1
                item["last_used_at"] = stamp
            _atomic_write(
                self.meta_dir / USAGE_FILE, json.dumps(usage, indent=2, sort_keys=True)
            )

    def usage_stats(self) -> dict[str, dict[str, Any]]:
        with self._usage_file_lock():
            return self._load_usage()

    def read_index(self) -> str:
        with self._write_lock():
            path = self.root / INDEX_FILE
            return path.read_text(encoding="utf-8") if path.exists() else ""

    def list_notes(self) -> list[dict[str, Any]]:
        with self._write_lock():
            rev = self._git_head()
            usage = self.usage_stats()
            items: list[dict[str, Any]] = []
            for rel in [INDEX_FILE, *self._topic_files_unlocked()]:
                full = self.root / rel
                content = full.read_text(encoding="utf-8")
                entries = parse_note_entries(content)
                slug = topic_slug(rel)
                stat = full.stat()
                stats = usage.get(slug, {})
                items.append(
                    {
                        "topic": slug,
                        "path": rel,
                        "is_index": rel == INDEX_FILE,
                        "title": topic_title(rel, content),
                        "summary": summary_for_index(rel, content),
                        "entry_count": len(entries),
                        "explicit_count": sum(1 for e in entries if e.explicit),
                        "reads": int(stats.get("reads", 0)),
                        "hits": int(stats.get("hits", 0)),
                        "last_used_at": stats.get("last_used_at"),
                        "updated_at": datetime.fromtimestamp(
                            stat.st_mtime, UTC
                        ).isoformat(),
                        "revision": rev,
                    }
                )
            return items

    def read_note(self, topic: str, *, record_usage: bool = True) -> dict[str, Any]:
        rel = normalize_topic(topic, allow_index=True)
        with self._write_lock():
            full = self.root / rel
            if not full.exists():
                raise MemoryError(f"Memory note not found: {topic}", status=404)
            content = full.read_text(encoding="utf-8")
            rev = self._git_head()
            entries = parse_note_entries(content)
            links = sorted(set(WIKILINK_RE.findall(content)))
            stat = full.stat()
        if record_usage and rel != INDEX_FILE:
            self._record_usage([rel], field_name="reads")
        usage = self.usage_stats().get(topic_slug(rel), {})
        return {
            "topic": topic_slug(rel),
            "path": rel,
            "is_index": rel == INDEX_FILE,
            "title": topic_title(rel, content),
            "content": content,
            "entries": [e.to_dict() for e in entries],
            "links": links,
            "reads": int(usage.get("reads", 0)),
            "hits": int(usage.get("hits", 0)),
            "last_used_at": usage.get("last_used_at"),
            "updated_at": datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(),
            "revision": rev,
        }

    def save_entry(
        self,
        topic: str,
        text: str,
        *,
        source: str = "",
        added: str | None = None,
        explicit: bool = False,
        pin_to_index: bool = False,
        replace_match: str = "",
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        clean = " ".join(text.strip().split())
        if not clean:
            raise MemoryError("Memory entry text cannot be empty")
        rel = normalize_topic(topic, allow_index=True)
        stamp = added or today_iso()

        def apply(rev: str | None) -> dict[str, Any]:
            with self._write_lock():
                self._assert_revision(rev)
                target = self.root / rel
                entry = MemoryEntry(
                    text=clean,
                    source=source,
                    added=stamp,
                    explicit=explicit,
                )
                changed_paths: list[str] = [rel]
                if rel == INDEX_FILE:
                    raw = (
                        target.read_text(encoding="utf-8")
                        if target.exists()
                        else "# Memory\n\n## Index\n"
                    )
                    header, entries, extra = split_index_document(raw)
                    entries = _upsert_entry_list(
                        entries, entry, replace_match=replace_match
                    )
                    topic_summaries = [
                        (
                            p,
                            summary_for_index(
                                p, (self.root / p).read_text(encoding="utf-8")
                            ),
                        )
                        for p in self._topic_files_unlocked()
                    ]
                    _atomic_write(
                        target,
                        render_index_document(header, entries, topic_summaries, extra),
                    )
                else:
                    if target.exists():
                        raw = target.read_text(encoding="utf-8")
                        title = topic_title(rel, raw)
                        entries = parse_note_entries(raw)
                    else:
                        title = topic_title(rel)
                        entries = []
                    entries = _upsert_entry_list(
                        entries, entry, replace_match=replace_match
                    )
                    _atomic_write(target, render_topic_document(title, entries))
                    if pin_to_index:
                        idx_path = self.root / INDEX_FILE
                        idx_raw = idx_path.read_text(encoding="utf-8")
                        idx_header, idx_entries, idx_extra = split_index_document(
                            idx_raw
                        )
                        idx_entries = _upsert_entry_list(
                            idx_entries, entry, replace_match=replace_match
                        )
                        topic_summaries = [
                            (
                                p,
                                summary_for_index(
                                    p, (self.root / p).read_text(encoding="utf-8")
                                ),
                            )
                            for p in self._topic_files_unlocked()
                        ]
                        _atomic_write(
                            idx_path,
                            render_index_document(
                                idx_header, idx_entries, topic_summaries, idx_extra
                            ),
                        )
                    else:
                        self._rebuild_index_unlocked()
                    changed_paths.append(INDEX_FILE)
                new_rev = self._commit_unlocked(
                    changed_paths,
                    f"Remember in {topic_slug(rel)}: {clean[:60]}",
                )
                return {
                    "topic": topic_slug(rel),
                    "path": rel,
                    "entry": entry.to_dict(),
                    "revision": new_rev,
                }

        if expected_revision is not None:
            return apply(expected_revision)
        return self.transact(apply)

    def write_note(
        self,
        topic: str,
        content: str,
        *,
        message: str | None = None,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        rel = normalize_topic(topic, allow_index=True)
        normalized_content = content.rstrip() + "\n"

        def apply(rev: str | None) -> dict[str, Any]:
            with self._write_lock():
                self._assert_revision(rev)
                target = self.root / rel
                if rel == INDEX_FILE:
                    header, entries, extra = split_index_document(normalized_content)
                    topic_summaries = [
                        (
                            p,
                            summary_for_index(
                                p, (self.root / p).read_text(encoding="utf-8")
                            ),
                        )
                        for p in self._topic_files_unlocked()
                    ]
                    _atomic_write(
                        target,
                        render_index_document(header, entries, topic_summaries, extra),
                    )
                    changed = [INDEX_FILE]
                else:
                    _atomic_write(target, normalized_content)
                    self._rebuild_index_unlocked()
                    changed = [rel, INDEX_FILE]
                commit_msg = message or f"Update {topic_slug(rel)}"
                new_rev = self._commit_unlocked(changed, commit_msg)
                return {
                    "topic": topic_slug(rel),
                    "path": rel,
                    "revision": new_rev,
                }

        if expected_revision is not None:
            return apply(expected_revision)
        return self.transact(apply)

    def delete_note(
        self,
        topic: str,
        *,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        rel = normalize_topic(topic, allow_index=True)
        if rel == INDEX_FILE:
            raise MemoryError("Cannot delete MEMORY.md index", status=400)

        def apply(rev: str | None) -> dict[str, Any]:
            with self._write_lock():
                self._assert_revision(rev)
                target = self.root / rel
                if not target.exists():
                    raise MemoryError(f"Memory note not found: {topic}", status=404)
                target.unlink()
                self._cleanup_empty_parents_unlocked(target)
                self._rebuild_index_unlocked()
                new_rev = self._commit_unlocked(
                    [rel, INDEX_FILE],
                    f"Delete {topic_slug(rel)}",
                )
                return {
                    "topic": topic_slug(rel),
                    "path": rel,
                    "deleted": True,
                    "revision": new_rev,
                }

        if expected_revision is not None:
            return apply(expected_revision)
        return self.transact(apply)

    def delete_entry(
        self,
        topic: str,
        match_text: str,
        *,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        rel = normalize_topic(topic, allow_index=True)
        needle = canonical_text(match_text)
        if not needle:
            raise MemoryError("Match text cannot be empty")

        def apply(rev: str | None) -> dict[str, Any]:
            with self._write_lock():
                self._assert_revision(rev)
                target = self.root / rel
                if not target.exists():
                    raise MemoryError(f"Memory note not found: {topic}", status=404)
                raw = target.read_text(encoding="utf-8")
                removed: list[str] = []
                if rel == INDEX_FILE:
                    header, entries, extra = split_index_document(raw)
                    kept: list[MemoryEntry] = []
                    for entry in entries:
                        if needle in canonical_text(entry.text):
                            removed.append(entry.text)
                        else:
                            kept.append(entry)
                    topic_summaries = [
                        (
                            p,
                            summary_for_index(
                                p, (self.root / p).read_text(encoding="utf-8")
                            ),
                        )
                        for p in self._topic_files_unlocked()
                    ]
                    _atomic_write(
                        target,
                        render_index_document(header, kept, topic_summaries, extra),
                    )
                    changed = [INDEX_FILE]
                else:
                    title = topic_title(rel, raw)
                    entries = parse_note_entries(raw)
                    kept = []
                    for entry in entries:
                        if needle in canonical_text(entry.text):
                            removed.append(entry.text)
                        else:
                            kept.append(entry)
                    if not kept and removed:
                        target.unlink()
                        self._cleanup_empty_parents_unlocked(target)
                    else:
                        _atomic_write(target, render_topic_document(title, kept))
                    self._rebuild_index_unlocked()
                    changed = [rel, INDEX_FILE]
                new_rev = self._commit_unlocked(
                    changed,
                    f"Forget in {topic_slug(rel)}: {match_text[:50]}",
                )
                return {
                    "topic": topic_slug(rel),
                    "removed": removed,
                    "revision": new_rev,
                }

        if expected_revision is not None:
            return apply(expected_revision)
        return self.transact(apply)

    def apply_snapshot(
        self,
        *,
        index_entries: list[MemoryEntry],
        topics: dict[str, tuple[str, list[MemoryEntry]]],
        message: str,
        expected_revision: str | None = None,
    ) -> tuple[str, str, list[str]]:
        with self._write_lock():
            commit_before = self._assert_revision(expected_revision)
            existing = set(self._topic_files_unlocked())
            normalized_topics: dict[str, tuple[str, list[MemoryEntry]]] = {}
            for raw_topic, (title, entries) in topics.items():
                if not entries:
                    continue
                rel = normalize_topic(raw_topic)
                normalized_topics[rel] = (title or topic_title(rel), entries)
            changed: list[str] = []
            for rel in sorted(existing - set(normalized_topics)):
                target = self.root / rel
                if target.exists():
                    target.unlink()
                    self._cleanup_empty_parents_unlocked(target)
                    changed.append(rel)
            for rel, (title, entries) in sorted(normalized_topics.items()):
                target = self.root / rel
                rendered = render_topic_document(title, entries)
                if (
                    not target.exists()
                    or target.read_text(encoding="utf-8") != rendered
                ):
                    _atomic_write(target, rendered)
                    changed.append(rel)
            idx_path = self.root / INDEX_FILE
            idx_raw = (
                idx_path.read_text(encoding="utf-8")
                if idx_path.exists()
                else "# Memory\n\n## Index\n"
            )
            header, _, extra = split_index_document(idx_raw)
            topic_summaries = [
                (p, summary_for_index(p, (self.root / p).read_text(encoding="utf-8")))
                for p in self._topic_files_unlocked()
            ]
            rendered_index = render_index_document(
                header, index_entries, topic_summaries, extra
            )
            if (
                not idx_path.exists()
                or idx_path.read_text(encoding="utf-8") != rendered_index
            ):
                _atomic_write(idx_path, rendered_index)
                changed.append(INDEX_FILE)
            commit_after = (
                self._commit_unlocked(changed, message) if changed else commit_before
            )
            return commit_before, commit_after, sorted(set(changed))

    def search(
        self,
        query: str,
        *,
        limit: int = 8,
        record_usage: bool = True,
    ) -> list[dict[str, Any]]:
        query_clean = query.strip().lower()
        terms = tokenize(query_clean)
        if not terms and not query_clean:
            return []
        term_set = set(terms)
        hits: list[dict[str, Any]] = []
        with self._write_lock():
            files = [INDEX_FILE, *self._topic_files_unlocked()]
            docs: list[tuple[str, str, list[MemoryEntry]]] = []
            for rel in files:
                content = (self.root / rel).read_text(encoding="utf-8")
                docs.append(
                    (rel, topic_title(rel, content), parse_note_entries(content))
                )
        for rel, title, entries in docs:
            slug = topic_slug(rel)
            path_tokens = set(tokenize(slug.replace("/", " ") + " " + title))
            path_overlap = len(term_set & path_tokens)
            for entry in entries:
                entry_lower = entry.text.lower()
                entry_tokens = set(tokenize(entry_lower))
                overlap = len(term_set & entry_tokens)
                substring = bool(
                    query_clean and len(query_clean) >= 3 and query_clean in entry_lower
                )
                partial = sum(
                    1
                    for term in term_set
                    if term not in entry_tokens
                    and any(
                        term in tok or tok in term
                        for tok in entry_tokens
                        if len(tok) >= 4
                    )
                )
                score = (
                    overlap * 3.0
                    + path_overlap * 1.5
                    + partial * 1.2
                    + (4.0 if substring else 0.0)
                    + (0.4 if entry.explicit else 0.0)
                )
                if score <= 0.5:
                    continue
                hits.append(
                    {
                        "topic": slug,
                        "path": rel,
                        "title": title,
                        "text": entry.text,
                        "source": entry.source,
                        "added": entry.added,
                        "explicit": entry.explicit,
                        "score": round(score, 2),
                    }
                )
        hits.sort(key=lambda item: (-item["score"], item["topic"], item["text"]))
        top = hits[: max(1, limit)]
        if record_usage and top:
            touched = sorted(
                {item["path"] for item in top if item["path"] != INDEX_FILE}
            )
            if touched:
                self._record_usage(touched, field_name="hits")
        return top

    def verify_index_integrity(self) -> tuple[bool, list[str]]:
        issues: list[str] = []
        with self._write_lock():
            status = self._git("status", "--porcelain")
            if status.stdout.strip():
                issues.append(f"Dirty git worktree: {status.stdout.strip()}")
            index_path = self.root / INDEX_FILE
            if not index_path.exists():
                issues.append("MEMORY.md is missing")
                return False, issues
            index_content = index_path.read_text(encoding="utf-8")
            topics = set(self._topic_files_unlocked())
            in_index_section = False
            linked: set[str] = set()
            for line in index_content.splitlines():
                stripped = line.strip()
                if stripped.lower() == INDEX_HEADING.lower():
                    in_index_section = True
                    continue
                if in_index_section and stripped.startswith("## "):
                    in_index_section = False
                if in_index_section:
                    for raw_link in WIKILINK_RE.findall(line):
                        rel = raw_link if raw_link.endswith(".md") else f"{raw_link}.md"
                        linked.add(rel)
                        if not (self.root / rel).is_file():
                            issues.append(f"Broken index link: [[{raw_link}]]")
            for rel in sorted(topics - linked):
                issues.append(f"Unlinked topic note: {rel}")
        return not issues, issues

    def migrate_hermes_files(self, memories_dir: Path | str) -> dict[str, Any]:
        source_dir = Path(memories_dir)
        if not source_dir.is_dir():
            return {"imported": 0}
        marker_path = self.meta_dir / MIGRATED_FILE
        imported = 0
        with self._write_lock():
            seen_hashes: set[str] = set()
            if marker_path.exists():
                with contextlib.suppress(OSError, ValueError):
                    seen_hashes = set(
                        json.loads(marker_path.read_text(encoding="utf-8"))
                    )
            targets = [
                (
                    source_dir / "USER.md",
                    "preferences/user.md",
                    "migrated:USER.md",
                    True,
                ),
                (
                    source_dir / "MEMORY.md",
                    "general/hermes.md",
                    "migrated:MEMORY.md",
                    False,
                ),
            ]
            new_entries: list[tuple[str, MemoryEntry, bool]] = []
            for file_path, dest_topic, source_tag, pin in targets:
                if not file_path.is_file():
                    continue
                raw = file_path.read_text(encoding="utf-8", errors="ignore").strip()
                if not raw:
                    continue
                chunks = (
                    raw.split(HERMES_ENTRY_DELIMITER)
                    if HERMES_ENTRY_DELIMITER in raw
                    else [
                        line.lstrip("-* ").strip()
                        for line in raw.splitlines()
                        if line.strip() and not line.strip().startswith("#")
                    ]
                )
                for chunk in chunks:
                    cleaned = " ".join(chunk.strip().split())
                    if not cleaned:
                        continue
                    digest = hashlib.sha256(
                        f"{source_tag}:{cleaned}".encode()
                    ).hexdigest()
                    if digest in seen_hashes:
                        continue
                    seen_hashes.add(digest)
                    new_entries.append(
                        (
                            dest_topic,
                            MemoryEntry(
                                text=cleaned,
                                source=source_tag,
                                added=today_iso(),
                                explicit=True,
                            ),
                            pin and len(cleaned) <= 180,
                        )
                    )
            if not new_entries:
                return {"imported": 0}
            changed: list[str] = []
            idx_path = self.root / INDEX_FILE
            idx_header, idx_entries, idx_extra = split_index_document(
                idx_path.read_text(encoding="utf-8")
            )
            by_topic: dict[str, list[MemoryEntry]] = {}
            for dest_topic, entry, pin in new_entries:
                by_topic.setdefault(dest_topic, []).append(entry)
                if pin:
                    idx_entries = _upsert_entry_list(idx_entries, entry)
                imported += 1
            for rel, entries in by_topic.items():
                target = self.root / rel
                existing_entries = (
                    parse_note_entries(target.read_text(encoding="utf-8"))
                    if target.exists()
                    else []
                )
                title = (
                    topic_title(rel, target.read_text(encoding="utf-8"))
                    if target.exists()
                    else topic_title(rel)
                )
                for entry in entries:
                    existing_entries = _upsert_entry_list(existing_entries, entry)
                _atomic_write(target, render_topic_document(title, existing_entries))
                changed.append(rel)
            topic_summaries = [
                (p, summary_for_index(p, (self.root / p).read_text(encoding="utf-8")))
                for p in self._topic_files_unlocked()
            ]
            _atomic_write(
                idx_path,
                render_index_document(
                    idx_header, idx_entries, topic_summaries, idx_extra
                ),
            )
            changed.append(INDEX_FILE)
            self._commit_unlocked(changed, f"Migrate {imported} Hermes memory entries")
            _atomic_write(marker_path, json.dumps(sorted(seen_hashes), indent=2))
            return {"imported": imported}

    def record_conversation(
        self,
        session_id: str,
        user_text: str,
        assistant_text: str,
        *,
        at: str | None = None,
    ) -> None:
        stamp = at or now_iso()
        day = stamp[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            day = today_iso()
        conv_dir = self.meta_dir / CONVERSATIONS_DIR
        conv_dir.mkdir(parents=True, exist_ok=True)
        path = conv_dir / f"{day}.jsonl"
        record = {
            "at": stamp,
            "session_id": session_id or "unknown",
            "user": user_text,
            "assistant": assistant_text,
        }
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with self._usage_file_lock():
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line)

    def read_conversations(
        self,
        *,
        since_iso: str | None = None,
        until_iso: str | None = None,
        state_db: Path | None = None,
    ) -> list[dict[str, Any]]:
        turns: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str]] = set()
        conv_dir = self.meta_dir / CONVERSATIONS_DIR
        if conv_dir.is_dir():
            for path in sorted(conv_dir.glob("*.jsonl")):
                for raw in path.read_text(
                    encoding="utf-8", errors="ignore"
                ).splitlines():
                    if not raw.strip():
                        continue
                    try:
                        item = json.loads(raw)
                    except ValueError:
                        continue
                    at = str(item.get("at") or "")
                    if since_iso and at and at < since_iso:
                        continue
                    if until_iso and at and at > until_iso:
                        continue
                    key = (
                        str(item.get("session_id") or ""),
                        str(item.get("user") or "").strip(),
                        str(item.get("assistant") or "").strip(),
                    )
                    if key in seen or not key[1]:
                        continue
                    seen.add(key)
                    turns.append(
                        {
                            "at": at,
                            "session_id": key[0],
                            "user": key[1],
                            "assistant": key[2],
                        }
                    )
        if state_db is not None and state_db.is_file():
            turns.extend(
                self._read_hermes_state_db(state_db, since_iso, until_iso, seen)
            )
        turns.sort(key=lambda item: item.get("at") or "")
        return turns

    def _read_hermes_state_db(
        self,
        state_db: Path,
        since_iso: str | None,
        until_iso: str | None,
        seen: set[tuple[str, str, str]],
    ) -> list[dict[str, Any]]:
        since_ts = datetime.fromisoformat(since_iso).timestamp() if since_iso else None
        until_ts = datetime.fromisoformat(until_iso).timestamp() if until_iso else None
        out: list[dict[str, Any]] = []
        try:
            with sqlite3.connect(
                f"file:{state_db}?mode=ro", uri=True, timeout=2.0
            ) as db:
                rows = db.execute(
                    "SELECT session_id, role, content, timestamp FROM messages "
                    "WHERE role IN ('user', 'assistant') AND content IS NOT NULL "
                    "ORDER BY session_id, id"
                ).fetchall()
        except sqlite3.Error:
            return []
        pending_user: dict[str, tuple[str, float]] = {}
        for session_id, role, content, timestamp in rows:
            ts = float(timestamp or 0.0)
            if since_ts is not None and ts < since_ts:
                continue
            if until_ts is not None and ts > until_ts:
                continue
            text = str(content or "").strip()
            if not text:
                continue
            sid = str(session_id or "unknown")
            if role == "user":
                pending_user[sid] = (text, ts)
            elif role == "assistant" and sid in pending_user:
                user_text, user_ts = pending_user.pop(sid)
                key = (sid, user_text, text)
                if key in seen:
                    continue
                seen.add(key)
                out.append(
                    {
                        "at": datetime.fromtimestamp(user_ts or ts, UTC).isoformat(),
                        "session_id": sid,
                        "user": user_text,
                        "assistant": text,
                    }
                )
        return out

    def list_dreams(self) -> list[dict[str, Any]]:
        path = self.meta_dir / DREAMS_FILE
        if not path.exists():
            return []
        runs: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not line.strip():
                continue
            with contextlib.suppress(ValueError):
                runs.append(json.loads(line))
        runs.reverse()
        return runs

    def record_dream(self, run: dict[str, Any]) -> dict[str, Any]:
        path = self.meta_dir / DREAMS_FILE
        with self._write_lock():
            self.meta_dir.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(run, ensure_ascii=False) + "\n")
        return run

    def revert_dream(self, dream_id: str) -> dict[str, Any]:
        with self._write_lock():
            path = self.meta_dir / DREAMS_FILE
            if not path.exists():
                raise MemoryError(f"Dream run not found: {dream_id}", status=404)
            runs = [
                json.loads(line)
                for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            target = next((r for r in runs if r.get("id") == dream_id), None)
            if target is None:
                raise MemoryError(f"Dream run not found: {dream_id}", status=404)
            if target.get("reverted"):
                return target
            commit_before = target.get("commit_before", "")
            commit_after = target.get("commit_after", "")
            if not commit_before or commit_before == commit_after:
                target["reverted"] = True
                target["reverted_at"] = now_iso()
                _atomic_write(
                    path,
                    "\n".join(json.dumps(r, ensure_ascii=False) for r in runs) + "\n",
                )
                return target
            tree_files = set(
                line.strip()
                for line in self._git(
                    "ls-tree", "-r", "--name-only", commit_before
                ).stdout.splitlines()
                if line.strip() and line.strip() != ".gitignore"
            )
            current_files = set([INDEX_FILE, *self._topic_files_unlocked()])
            changed: list[str] = []
            for rel in sorted(current_files - tree_files):
                full = self.root / rel
                if full.exists():
                    full.unlink()
                    self._cleanup_empty_parents_unlocked(full)
                    changed.append(rel)
            for rel in sorted(tree_files):
                restored = self._git("show", f"{commit_before}:{rel}").stdout
                _atomic_write(self.root / rel, restored)
                changed.append(rel)
            self._rebuild_index_unlocked()
            if INDEX_FILE not in changed:
                changed.append(INDEX_FILE)
            revert_commit = self._commit_unlocked(
                changed,
                f"Revert dream {dream_id}",
            )
            target["reverted"] = True
            target["reverted_at"] = now_iso()
            target["revert_commit"] = revert_commit
            _atomic_write(
                path, "\n".join(json.dumps(r, ensure_ascii=False) for r in runs) + "\n"
            )
            return target


def _upsert_entry_list(
    entries: list[MemoryEntry],
    new_entry: MemoryEntry,
    *,
    replace_match: str = "",
) -> list[MemoryEntry]:
    new_canon = canonical_text(new_entry.text)
    replace_canon = canonical_text(replace_match) if replace_match else ""
    out: list[MemoryEntry] = []
    replaced = False
    for existing in entries:
        existing_canon = canonical_text(existing.text)
        is_match = bool(
            (replace_canon and replace_canon in existing_canon)
            or existing_canon == new_canon
        )
        if is_match and not replaced:
            merged = MemoryEntry(
                text=new_entry.text,
                source=merge_sources(existing.source, new_entry.source),
                added=new_entry.added or existing.added,
                explicit=existing.explicit or new_entry.explicit,
                meta={**existing.meta, **new_entry.meta},
            )
            out.append(merged)
            replaced = True
        elif not is_match:
            out.append(existing)
    if not replaced:
        out.append(new_entry)
    return out
