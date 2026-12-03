import json
import logging
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from .drive import (
    INDEX_FILE,
    MemoryDrive,
    MemoryEntry,
    RevisionConflictError,
    canonical_text,
    merge_sources,
    normalize_topic,
    now_iso,
    parse_note_entries,
    split_index_document,
    today_iso,
    tokenize,
    topic_slug,
    topic_title,
)
from .extract import (
    ExtractedFact,
    call_responses_json,
    classify_topic,
    contains_secret,
    extract_deterministic,
    extract_with_llm,
)

logger = logging.getLogger("slate.memory.dream")

TRANSIENT_RE = re.compile(
    r"\b(?:weather\s+today|forecast\s+today|right\s+now|just\s+asked|"
    r"asked\s+about\s+the\s+weather|one-off|temporary\s+reminder|"
    r"set\s+a\s+timer\s+for\s+\d+\s+(?:second|minute)|this\s+afternoon\s+only|"
    r"earlier\s+today)\b",
    re.IGNORECASE,
)

DREAM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "index_entries": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "source": {"type": "string"},
                    "added": {"type": "string"},
                    "explicit": {"type": "boolean"},
                },
                "required": ["text", "source", "added", "explicit"],
                "additionalProperties": False,
            },
        },
        "topics": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string"},
                    "title": {"type": "string"},
                    "entries": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "text": {"type": "string"},
                                "source": {"type": "string"},
                                "added": {"type": "string"},
                                "explicit": {"type": "boolean"},
                            },
                            "required": ["text", "source", "added", "explicit"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["topic", "title", "entries"],
                "additionalProperties": False,
            },
        },
        "added": {"type": "array", "items": {"type": "string"}},
        "merged": {"type": "array", "items": {"type": "string"}},
        "dropped": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "index_entries", "topics", "added", "merged", "dropped"],
    "additionalProperties": False,
}

DREAM_SYSTEM = (
    "You are Slate's nightly memory consolidation job (Dreaming). Given the current "
    "memory drive, usage statistics, and recent conversations, produce a cleaner, "
    "consolidated memory drive.\n"
    "Rules:\n"
    "1. Add durable lessons, preferences, corrections, people, places, and decisions "
    "from the conversations that are not yet stored. Never write session summaries.\n"
    "2. Merge overlapping or duplicate entries into one crisp entry, combining their "
    "source values as comma-separated items and setting explicit true if any merged "
    "entry had explicit true.\n"
    "3. Drop transient one-off details and old unused non-explicit notes.\n"
    "4. NEVER drop any entry marked explicit=true.\n"
    "5. NEVER remove or blank out source links on kept or merged entries.\n"
    "6. Keep index_entries short: only general always-needed preferences; put topic "
    "details into topic files."
)

NUMBERS_RE = re.compile(r"\d+")


def _numbers(text: str) -> set[str]:
    return set(NUMBERS_RE.findall(text))


def _token_similarity(a: str, b: str) -> float:
    if _numbers(a) != _numbers(b):
        return 0.0
    ta = set(tokenize(a))
    tb = set(tokenize(b))
    if not ta or not tb:
        return 1.0 if canonical_text(a) == canonical_text(b) else 0.0
    union = ta | tb
    return len(ta & tb) / len(union)


def _is_covered(
    entry: MemoryEntry, candidates: list[MemoryEntry]
) -> MemoryEntry | None:
    target_canon = canonical_text(entry.text)
    target_tokens = set(tokenize(entry.text))
    target_nums = _numbers(entry.text)
    best: MemoryEntry | None = None
    best_score = 0.0
    for candidate in candidates:
        if target_nums and not target_nums.issubset(_numbers(candidate.text)):
            continue
        cand_canon = canonical_text(candidate.text)
        if cand_canon == target_canon or (
            len(target_canon) >= 8 and target_canon in cand_canon
        ):
            return candidate
        if target_tokens:
            cand_tokens = set(tokenize(candidate.text))
            coverage = len(target_tokens & cand_tokens) / len(target_tokens)
            if coverage >= 0.7 and coverage > best_score:
                best = candidate
                best_score = coverage
    return best


def _entry_age_days(added: str, now: datetime) -> int | None:
    if not added:
        return None
    try:
        dt = datetime.strptime(added[:10], "%Y-%m-%d").replace(tzinfo=UTC)
    except ValueError:
        return None
    return max(0, (now - dt).days)


def _is_transient(entry: MemoryEntry) -> bool:
    if entry.explicit:
        return False
    return bool(TRANSIENT_RE.search(entry.text))


def _is_stale_unused(
    entry: MemoryEntry,
    usage: dict[str, Any],
    *,
    stale_days: int,
    now: datetime,
) -> bool:
    if entry.explicit:
        return False
    uses = int(usage.get("reads", 0)) + int(usage.get("hits", 0))
    if uses > 0:
        return False
    age = _entry_age_days(entry.added, now)
    return age is not None and age >= stale_days


def _merge_entry_list(
    entries: list[MemoryEntry],
) -> tuple[list[MemoryEntry], list[str]]:
    merged_out: list[MemoryEntry] = []
    merge_notes: list[str] = []
    for entry in entries:
        matched_index: int | None = None
        for idx, existing in enumerate(merged_out):
            sim = _token_similarity(existing.text, entry.text)
            c_exist = canonical_text(existing.text)
            c_new = canonical_text(entry.text)
            if _numbers(existing.text) == _numbers(entry.text) and (
                sim >= 0.65
                or c_exist == c_new
                or (len(c_exist) >= 12 and c_exist in c_new)
                or (len(c_new) >= 12 and c_new in c_exist)
            ):
                matched_index = idx
                break
        if matched_index is None:
            merged_out.append(entry)
            continue
        existing = merged_out[matched_index]
        if (
            existing.explicit
            and not entry.explicit
            and canonical_text(existing.text) not in canonical_text(entry.text)
        ):
            chosen_text = existing.text
        elif (
            entry.explicit
            and not existing.explicit
            and canonical_text(entry.text) not in canonical_text(existing.text)
        ):
            chosen_text = entry.text
        else:
            chosen_text = (
                entry.text
                if (
                    entry.added >= existing.added
                    and len(entry.text) >= len(existing.text)
                )
                or len(entry.text) > len(existing.text) + 12
                else existing.text
            )
        combined = MemoryEntry(
            text=chosen_text,
            source=merge_sources(existing.source, entry.source),
            added=max(existing.added, entry.added) or existing.added or entry.added,
            explicit=existing.explicit or entry.explicit,
            meta={**existing.meta, **entry.meta},
        )
        merged_out[matched_index] = combined
        if canonical_text(existing.text) != canonical_text(entry.text):
            merge_notes.append(f"Merged '{entry.text}' with '{existing.text}'")
    return merged_out, merge_notes


def _read_drive_state(
    drive: MemoryDrive,
) -> tuple[
    str, list[MemoryEntry], dict[str, tuple[str, list[MemoryEntry]]], dict[str, Any]
]:
    rev = drive.revision()
    idx_raw = drive.read_index()
    _, idx_entries, _ = split_index_document(idx_raw)
    topics: dict[str, tuple[str, list[MemoryEntry]]] = {}
    for item in drive.list_notes():
        if item["is_index"]:
            continue
        note = drive.read_note(item["topic"], record_usage=False)
        topics[item["topic"]] = (
            note["title"],
            parse_note_entries(note["content"]),
        )
    usage = drive.usage_stats()
    return rev, idx_entries, topics, usage


def _deterministic_dream_plan(
    *,
    index_entries: list[MemoryEntry],
    topics: dict[str, tuple[str, list[MemoryEntry]]],
    usage: dict[str, Any],
    new_facts: list[ExtractedFact],
    stale_days: int,
    now: datetime,
) -> dict[str, Any]:
    next_index = list(index_entries)
    next_topics: dict[str, tuple[str, list[MemoryEntry]]] = {
        slug: (title, list(entries)) for slug, (title, entries) in topics.items()
    }
    added_log: list[str] = []
    merged_log: list[str] = []
    dropped_log: list[str] = []

    all_existing: list[MemoryEntry] = list(next_index)
    for _, entries in next_topics.values():
        all_existing.extend(entries)

    for fact in new_facts:
        entry = fact.to_entry()
        if _is_covered(entry, all_existing) is not None:
            continue
        slug = fact.topic
        title, entries = next_topics.get(
            slug,
            (topic_title(normalize_topic(slug)), []),
        )
        entries.append(entry)
        next_topics[slug] = (title, entries)
        if fact.pin_to_index:
            next_index.append(entry)
        all_existing.append(entry)
        added_log.append(f"[{slug}] {entry.text}")

    cleaned_topics: dict[str, tuple[str, list[MemoryEntry]]] = {}
    for slug, (title, entries) in sorted(next_topics.items()):
        topic_usage = usage.get(slug, {})
        kept: list[MemoryEntry] = []
        for entry in entries:
            if _is_transient(entry):
                dropped_log.append(f"[{slug}] transient: {entry.text}")
                continue
            if _is_stale_unused(entry, topic_usage, stale_days=stale_days, now=now):
                dropped_log.append(f"[{slug}] unused ({stale_days}d+): {entry.text}")
                continue
            kept.append(entry)
        deduped, merges = _merge_entry_list(kept)
        merged_log.extend(f"[{slug}] {item}" for item in merges)
        if deduped:
            cleaned_topics[slug] = (title, deduped)

    kept_index: list[MemoryEntry] = []
    for entry in next_index:
        if _is_transient(entry):
            dropped_log.append(f"[MEMORY] transient: {entry.text}")
            continue
        kept_index.append(entry)
    cleaned_index, idx_merges = _merge_entry_list(kept_index)
    merged_log.extend(f"[MEMORY] {item}" for item in idx_merges)

    parts: list[str] = []
    if added_log:
        parts.append(f"added {len(added_log)}")
    if merged_log:
        parts.append(f"merged {len(merged_log)}")
    if dropped_log:
        parts.append(f"dropped {len(dropped_log)}")
    summary = (
        "Consolidated memory: " + ", ".join(parts) + "."
        if parts
        else "Reviewed memory drive; no changes needed."
    )
    return {
        "summary": summary,
        "index_entries": cleaned_index,
        "topics": cleaned_topics,
        "added": added_log,
        "merged": merged_log,
        "dropped": dropped_log,
    }


def _llm_dream_plan(
    *,
    index_entries: list[MemoryEntry],
    topics: dict[str, tuple[str, list[MemoryEntry]]],
    usage: dict[str, Any],
    conversations: list[dict[str, Any]],
    new_facts: list[ExtractedFact],
    stale_days: int,
    now: datetime,
    api_key: str,
    model: str | None = None,
) -> dict[str, Any]:
    snapshot = {
        "today": today_iso(now),
        "stale_days": stale_days,
        "index_entries": [e.to_dict() for e in index_entries],
        "topics": [
            {
                "topic": slug,
                "title": title,
                "usage": usage.get(slug, {"reads": 0, "hits": 0, "last_used_at": None}),
                "entries": [e.to_dict() for e in entries],
            }
            for slug, (title, entries) in sorted(topics.items())
        ],
        "candidate_new_facts": [
            {
                "topic": f.topic,
                "text": f.text,
                "source": f.source,
                "added": f.added,
                "explicit": f.explicit,
                "pin_to_index": f.pin_to_index,
            }
            for f in new_facts
        ],
        "recent_conversations": [
            {
                "at": turn.get("at", ""),
                "session_id": turn.get("session_id", ""),
                "user": str(turn.get("user", ""))[:600],
                "assistant": str(turn.get("assistant", ""))[:400],
            }
            for turn in conversations[-40:]
        ],
    }
    raw = call_responses_json(
        system=DREAM_SYSTEM,
        user=json.dumps(snapshot, ensure_ascii=False),
        schema_name="memory_dream_plan",
        schema=DREAM_SCHEMA,
        api_key=api_key,
        model=model,
        timeout=60.0,
    )
    parsed_index = [
        MemoryEntry(
            text=str(item["text"]).strip(),
            source=str(item["source"]).strip(),
            added=str(item["added"]).strip() or today_iso(now),
            explicit=bool(item["explicit"]),
        )
        for item in raw.get("index_entries") or []
        if str(item.get("text") or "").strip()
        and not contains_secret(str(item["text"]))
    ]
    parsed_topics: dict[str, tuple[str, list[MemoryEntry]]] = {}
    for item in raw.get("topics") or []:
        raw_slug = str(item.get("topic") or "").strip()
        if not raw_slug:
            continue
        try:
            rel = normalize_topic(raw_slug)
        except ValueError:
            rel = normalize_topic(classify_topic(str(item.get("title") or "general")))
        slug = topic_slug(rel)
        entries = [
            MemoryEntry(
                text=str(e["text"]).strip(),
                source=str(e["source"]).strip(),
                added=str(e["added"]).strip() or today_iso(now),
                explicit=bool(e["explicit"]),
            )
            for e in item.get("entries") or []
            if str(e.get("text") or "").strip() and not contains_secret(str(e["text"]))
        ]
        if entries:
            parsed_topics[slug] = (
                str(item.get("title") or topic_title(rel)).strip(),
                entries,
            )
    return {
        "summary": str(raw.get("summary") or "Consolidated memory drive.").strip(),
        "index_entries": parsed_index,
        "topics": parsed_topics,
        "added": [str(x) for x in raw.get("added") or []],
        "merged": [str(x) for x in raw.get("merged") or []],
        "dropped": [str(x) for x in raw.get("dropped") or []],
    }


def _enforce_dream_invariants(
    *,
    dream_id: str,
    before_index: list[MemoryEntry],
    before_topics: dict[str, tuple[str, list[MemoryEntry]]],
    plan: dict[str, Any],
    now: datetime,
) -> dict[str, Any]:
    stamp = today_iso(now)
    index_entries: list[MemoryEntry] = list(plan.get("index_entries") or [])
    topics: dict[str, tuple[str, list[MemoryEntry]]] = {}
    for raw_slug, (title, entries) in (plan.get("topics") or {}).items():
        if not entries:
            continue
        rel = normalize_topic(raw_slug)
        slug = topic_slug(rel)
        topics[slug] = (title or topic_title(rel), list(entries))

    def topic_post_entries() -> list[MemoryEntry]:
        items: list[MemoryEntry] = []
        for _, entries in topics.values():
            items.extend(entries)
        return items

    before_all: list[tuple[str, MemoryEntry]] = [(INDEX_FILE, e) for e in before_index]
    for slug, (_, entries) in before_topics.items():
        for entry in entries:
            before_all.append((slug, entry))

    for pre_entry in before_index:
        covered = _is_covered(pre_entry, index_entries)
        if covered is not None:
            if pre_entry.source:
                covered.source = merge_sources(covered.source, pre_entry.source)
            if pre_entry.explicit:
                covered.explicit = True
            if not covered.added:
                covered.added = pre_entry.added or stamp
            continue
        if pre_entry.explicit:
            index_entries.append(
                MemoryEntry(
                    text=pre_entry.text,
                    source=pre_entry.source or f"dream:{dream_id}",
                    added=pre_entry.added or stamp,
                    explicit=True,
                    meta=dict(pre_entry.meta),
                )
            )

    post_topics_list = topic_post_entries()
    for slug, (orig_title, pre_entries) in before_topics.items():
        for pre_entry in pre_entries:
            covered = _is_covered(pre_entry, post_topics_list)
            if covered is not None:
                if pre_entry.source:
                    covered.source = merge_sources(covered.source, pre_entry.source)
                if pre_entry.explicit:
                    covered.explicit = True
                if not covered.added:
                    covered.added = pre_entry.added or stamp
                continue
            if pre_entry.explicit:
                restored = MemoryEntry(
                    text=pre_entry.text,
                    source=pre_entry.source or f"dream:{dream_id}",
                    added=pre_entry.added or stamp,
                    explicit=True,
                    meta=dict(pre_entry.meta),
                )
                title, entries = topics.get(slug, (orig_title, []))
                entries.append(restored)
                topics[slug] = (title, entries)
                post_topics_list.append(restored)

    for entry in index_entries:
        if not entry.source:
            entry.source = f"dream:{dream_id}"
        if not entry.added:
            entry.added = stamp
    for slug, (title, entries) in list(topics.items()):
        for entry in entries:
            if not entry.source:
                entry.source = f"dream:{dream_id}"
            if not entry.added:
                entry.added = stamp
        deduped, _ = _merge_entry_list(entries)
        topics[slug] = (title, deduped)
    index_entries, _ = _merge_entry_list(index_entries)

    explicit_canons = {canonical_text(e.text) for _, e in before_all if e.explicit}
    filtered_dropped = [
        item
        for item in (plan.get("dropped") or [])
        if not any(
            canon and canon in canonical_text(str(item)) for canon in explicit_canons
        )
    ]
    return {
        "summary": str(plan.get("summary") or "Consolidated memory drive."),
        "index_entries": index_entries,
        "topics": topics,
        "added": list(plan.get("added") or []),
        "merged": list(plan.get("merged") or []),
        "dropped": filtered_dropped,
    }


def run_dream(
    drive: MemoryDrive,
    *,
    since_iso: str | None = None,
    until_iso: str | None = None,
    state_db: Path | None = None,
    stale_days: int = 14,
    now: datetime | None = None,
    api_key: str | None = None,
    model: str | None = None,
    use_llm: bool = True,
    planner: Callable[
        [
            list[MemoryEntry],
            dict[str, tuple[str, list[MemoryEntry]]],
            list[dict[str, Any]],
            list[ExtractedFact],
        ],
        dict[str, Any],
    ]
    | None = None,
) -> dict[str, Any]:
    current_time = now or datetime.now(UTC)
    if since_iso is None:
        since_iso = (current_time - timedelta(days=1)).isoformat()
    resolved_key = (
        api_key if api_key is not None else os.environ.get("OPENAI_API_KEY", "").strip()
    )
    dream_id = f"dream-{current_time.strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:6]}"
    conversations = drive.read_conversations(
        since_iso=since_iso,
        until_iso=until_iso,
        state_db=state_db,
    )

    new_facts: list[ExtractedFact] = []
    for turn in conversations:
        new_facts.extend(
            extract_deterministic(
                str(turn.get("user") or ""),
                str(turn.get("assistant") or ""),
                session_id=str(turn.get("session_id") or ""),
                added=str(turn.get("at") or "")[:10] or today_iso(current_time),
            )
        )
    mode = "deterministic"
    if use_llm and resolved_key and conversations and planner is None:
        try:
            llm_facts = extract_with_llm(
                conversations,
                api_key=resolved_key,
                model=model,
            )
            new_facts.extend(llm_facts)
            mode = "llm"
        except Exception:
            logger.warning(
                "slate.memory.dream: LLM extraction failed; falling back", exc_info=True
            )

    for attempt in range(8):
        rev, before_index, before_topics, usage = _read_drive_state(drive)
        if planner is not None:
            raw_plan = planner(before_index, before_topics, conversations, new_facts)
            mode = "custom"
        elif use_llm and resolved_key:
            try:
                raw_plan = _llm_dream_plan(
                    index_entries=before_index,
                    topics=before_topics,
                    usage=usage,
                    conversations=conversations,
                    new_facts=new_facts,
                    stale_days=stale_days,
                    now=current_time,
                    api_key=resolved_key,
                    model=model,
                )
                mode = "llm"
            except Exception:
                logger.warning(
                    "slate.memory.dream: LLM consolidation failed; using deterministic",
                    exc_info=True,
                )
                raw_plan = _deterministic_dream_plan(
                    index_entries=before_index,
                    topics=before_topics,
                    usage=usage,
                    new_facts=new_facts,
                    stale_days=stale_days,
                    now=current_time,
                )
                mode = "deterministic"
        else:
            raw_plan = _deterministic_dream_plan(
                index_entries=before_index,
                topics=before_topics,
                usage=usage,
                new_facts=new_facts,
                stale_days=stale_days,
                now=current_time,
            )

        safe_plan = _enforce_dream_invariants(
            dream_id=dream_id,
            before_index=before_index,
            before_topics=before_topics,
            plan=raw_plan,
            now=current_time,
        )
        try:
            commit_before, commit_after, updated_files = drive.apply_snapshot(
                index_entries=safe_plan["index_entries"],
                topics=safe_plan["topics"],
                message=f"Dream {dream_id}: {safe_plan['summary'][:72]}",
                expected_revision=rev,
            )
            break
        except RevisionConflictError:
            if attempt == 7:
                raise
    run_record = {
        "id": dream_id,
        "at": now_iso(current_time),
        "mode": mode,
        "since": since_iso,
        "until": until_iso,
        "conversations_read": len(conversations),
        "commit_before": commit_before,
        "commit_after": commit_after,
        "summary": safe_plan["summary"],
        "added": safe_plan["added"],
        "merged": safe_plan["merged"],
        "dropped": safe_plan["dropped"],
        "updated_files": updated_files,
        "reverted": False,
    }
    return drive.record_dream(run_record)
