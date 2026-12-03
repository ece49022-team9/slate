import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from .drive import MemoryEntry, canonical_text, normalize_topic, today_iso

DEFAULT_MEMORY_MODEL = "gpt-5.4-mini"

SECRET_RE = re.compile(
    r"(?:\b(?:sk-[a-zA-Z0-9]{16,}|ghp_[a-zA-Z0-9]{20,}|api[_ -]?key|secret[_ -]?key|"
    r"password\s+is|passphrase\s+is|credit\s+card|cvv|social\s+security|ssn)\b|"
    r"\b(?:\d[ -]?){13,19}\b)",
    re.IGNORECASE,
)

REMEMBER_RE = re.compile(
    r"^(?:hey\s+slate[,\s]+)?(?:can\s+you\s+|could\s+you\s+|would\s+you\s+)?"
    r"(?:please\s+)?(?:remember|don't\s+forget|do\s+not\s+forget|keep\s+in\s+mind|"
    r"make\s+a\s+note|note)\s*(?:that\s+|to\s+remember\s+that\s+)?(.+)$",
    re.IGNORECASE,
)

CALL_ME_RE = re.compile(
    r"\b(?:call\s+me|my\s+name\s+is|i\s+go\s+by)\s+([A-Z][a-zA-Z'-]+(?:\s+[A-Z][a-zA-Z'-]+)?)",
    re.IGNORECASE,
)

PREFERENCE_RE = re.compile(
    r"\b(?:i\s+(?:really\s+)?(?:prefer|like|love|hate|dislike|always|never|usually|"
    r"drink|take\s+my\s+coffee|am\s+allergic\s+to|am\s+vegetarian|am\s+vegan|"
    r"avoid|eat|use)|my\s+(?:favorite|preferred|default)\s+"
    r"[a-z0-9 '-]{1,30}\s+is)\s+([^?.!;\n]+)",
    re.IGNORECASE,
)

MY_FACT_RE = re.compile(
    r"\bmy\s+([a-z][a-z0-9' -]{1,36})\s+(?:is|are)\s+([^?.!;\n]+)",
    re.IGNORECASE,
)

PLACE_RE = re.compile(
    r"\bi\s+(?:live|work|study|go\s+to\s+school|am\s+based)\s+(?:in|at)\s+([^?.!;\n]+)",
    re.IGNORECASE,
)

DECISION_RE = re.compile(
    r"\b(?:i|we)\s+(?:decided|agreed|chose|switched|moved)\s+(?:to\s+)?([^?.!;\n]+)",
    re.IGNORECASE,
)

CORRECTION_RE = re.compile(
    r"^(?:actually|no|correction|wait)[,:\s]+((?:i|my|we|it)\s+[^?.!\n]+)",
    re.IGNORECASE,
)

QUESTION_ONLY_RE = re.compile(
    r"^(?:what|when|where|who|why|how|which|is|are|do|does|did|can|could|would|"
    r"will|should|tell\s+me|check|look\s+up|find|search|remind\s+me\s+what)\b",
    re.IGNORECASE,
)

TOPIC_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "preferences/general",
        (
            "prefer",
            "favorite",
            "allergic",
            "allergy",
            "vegetarian",
            "vegan",
            "coffee",
            "tea",
            "milk",
            "food",
            "drink",
            "music",
            "temperature",
            "celsius",
            "fahrenheit",
            "concise",
            "brief",
            "call me",
            "pronoun",
            "sleep",
            "wake",
            "morning",
            "evening",
        ),
    ),
    (
        "people/contacts",
        (
            "sister",
            "brother",
            "mom",
            "mother",
            "dad",
            "father",
            "wife",
            "husband",
            "girlfriend",
            "boyfriend",
            "partner",
            "friend",
            "boss",
            "manager",
            "advisor",
            "doctor",
            "dentist",
            "teammate",
            "coworker",
            "colleague",
            "neighbor",
            "dog",
            "cat",
        ),
    ),
    (
        "places/locations",
        (
            "live in",
            "lives in",
            "based in",
            "address",
            "apartment",
            "home",
            "office",
            "campus",
            "school",
            "university",
            "gym",
            "hometown",
            "city",
            "work at",
        ),
    ),
    (
        "decisions/plans",
        (
            "decided",
            "agreed",
            "chose",
            "deadline",
            "launch",
            "project",
            "graduat",
            "trip",
            "flight",
            "schedule",
            "routine",
            "switched to",
        ),
    ),
    (
        "lessons/codes",
        (
            "lock",
            "locker",
            "code",
            "gate",
            "garage",
            "mailbox",
            "storage",
            "luggage",
            "door",
            "parking",
            "spot",
            "unit",
            "number",
        ),
    ),
)


@dataclass
class ExtractedFact:
    topic: str
    text: str
    explicit: bool = False
    pin_to_index: bool = False
    source: str = ""
    added: str = ""

    def to_entry(self) -> MemoryEntry:
        return MemoryEntry(
            text=self.text,
            source=self.source,
            added=self.added or today_iso(),
            explicit=self.explicit,
        )


def contains_secret(text: str) -> bool:
    return bool(SECRET_RE.search(text))


def classify_topic(text: str) -> str:
    lower = text.lower()
    for topic, keywords in TOPIC_KEYWORDS:
        if any(word in lower for word in keywords):
            return topic
    return "facts/general"


def _clean_sentence(text: str) -> str:
    cleaned = " ".join(text.strip().split()).rstrip(" .!?;,")
    if not cleaned:
        return ""
    if cleaned[0].islower():
        cleaned = cleaned[0].upper() + cleaned[1:]
    return cleaned


def _split_clauses(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+|\n+", text.strip())
    return [part.strip() for part in parts if part.strip()]


def extract_deterministic(
    user_text: str,
    assistant_text: str = "",
    *,
    session_id: str = "",
    added: str | None = None,
) -> list[ExtractedFact]:
    raw = " ".join(user_text.strip().split())
    if not raw or len(raw) < 4 or contains_secret(raw):
        return []
    source = f"session:{session_id}" if session_id else "session:unknown"
    stamp = added or today_iso()
    results: list[ExtractedFact] = []
    seen: set[str] = set()

    def push(
        text: str,
        *,
        explicit: bool,
        topic: str | None = None,
        pin: bool = False,
    ) -> None:
        cleaned = _clean_sentence(text)
        if (
            not cleaned
            or len(cleaned) < 4
            or len(cleaned) > 260
            or contains_secret(cleaned)
        ):
            return
        canon = canonical_text(cleaned)
        if not canon or canon in seen:
            return
        seen.add(canon)
        chosen = topic or classify_topic(cleaned)
        results.append(
            ExtractedFact(
                topic=chosen,
                text=cleaned,
                explicit=explicit,
                pin_to_index=pin and len(cleaned) <= 160,
                source=source,
                added=stamp,
            )
        )

    for clause in _split_clauses(raw):
        rem = REMEMBER_RE.match(clause)
        if rem:
            body = rem.group(1).strip().rstrip(".!?")
            if body and not body.endswith("?"):
                topic = classify_topic(body)
                push(
                    body,
                    explicit=True,
                    topic=topic,
                    pin=topic
                    in ("preferences/general", "places/locations", "lessons/codes"),
                )
            continue

        if clause.endswith("?") or QUESTION_ONLY_RE.match(clause):
            continue

        corr = CORRECTION_RE.match(clause)
        if corr:
            body = corr.group(1).strip().rstrip(".!?")
            push(body, explicit=True, pin=True)
            continue

        name_match = CALL_ME_RE.search(clause)
        if name_match:
            push(
                f"User goes by {name_match.group(1).strip()}",
                explicit=True,
                topic="preferences/general",
                pin=True,
            )

        pref_match = PREFERENCE_RE.search(clause)
        if pref_match:
            push(
                pref_match.group(0),
                explicit=True,
                topic=classify_topic(pref_match.group(0)),
                pin=True,
            )

        fact_match = MY_FACT_RE.search(clause)
        if fact_match:
            subject = fact_match.group(1).strip()
            value = fact_match.group(2).strip().rstrip(".!?")
            if subject and value and len(value) <= 140:
                phrase = f"My {subject} is {value}"
                topic = classify_topic(phrase)
                push(
                    phrase,
                    explicit=True,
                    topic=topic,
                    pin=topic in ("preferences/general", "lessons/codes"),
                )

        place_match = PLACE_RE.search(clause)
        if place_match:
            push(
                place_match.group(0),
                explicit=True,
                topic="places/locations",
                pin=True,
            )

        dec_match = DECISION_RE.search(clause)
        if dec_match:
            push(
                dec_match.group(0),
                explicit=False,
                topic="decisions/plans",
                pin=False,
            )

    return results


def _extract_response_text(payload: dict[str, Any]) -> str:
    if isinstance(payload.get("output_text"), str) and payload["output_text"].strip():
        return payload["output_text"]
    parts: list[str] = []
    for item in payload.get("output") or []:
        if not isinstance(item, dict):
            continue
        for content in item.get("content") or []:
            if isinstance(content, dict) and isinstance(content.get("text"), str):
                parts.append(content["text"])
    return "\n".join(parts).strip()


def call_responses_json(
    *,
    system: str,
    user: str,
    schema_name: str,
    schema: dict[str, Any],
    api_key: str,
    model: str | None = None,
    base_url: str | None = None,
    timeout: float = 45.0,
) -> dict[str, Any]:
    chosen_model = model or os.environ.get("SLATE_MEMORY_MODEL") or DEFAULT_MEMORY_MODEL
    endpoint = (
        base_url or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1"
    ).rstrip("/") + "/responses"
    body = {
        "model": chosen_model,
        "input": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "text": {
            "format": {
                "type": "json_schema",
                "name": schema_name,
                "strict": True,
                "schema": schema,
            }
        },
    }
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    raw = _extract_response_text(payload)
    if not raw:
        raise ValueError("Empty structured response from memory model")
    return json.loads(raw)


EXTRACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "facts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string"},
                    "text": {"type": "string"},
                    "explicit": {"type": "boolean"},
                    "pin_to_index": {"type": "boolean"},
                    "session_id": {"type": "string"},
                    "added": {"type": "string"},
                },
                "required": [
                    "topic",
                    "text",
                    "explicit",
                    "pin_to_index",
                    "session_id",
                    "added",
                ],
                "additionalProperties": False,
            },
        }
    },
    "required": ["facts"],
    "additionalProperties": False,
}

EXTRACTION_SYSTEM = (
    "Extract durable personal memory entries from user conversations for an AI voice "
    "assistant. Save only lasting preferences, corrections, personal facts, people, "
    "places, projects, dates, counts, purchases, hobbies, plans, and decisions. "
    "Never write session summaries or transient chatter like weather or greetings. "
    "Never save passwords, API keys, or card numbers. Keep each entry a concise, "
    "specific factual sentence preserving exact names, numbers, dates, and updates. "
    "Group into clean lowercase topic paths like preferences/food, people/family, "
    "places/home, projects/work, hobbies/sports, or events/travel. Set explicit true "
    "when the user directly states a preference, profile fact, correction, or asks to "
    "remember something. Set pin_to_index true only for core always-relevant user "
    "preferences or identity facts."
)


def extract_with_llm(
    turns: list[dict[str, Any]],
    *,
    api_key: str,
    model: str | None = None,
    base_url: str | None = None,
) -> list[ExtractedFact]:
    if not turns:
        return []
    lines: list[str] = []
    for turn in turns:
        sid = str(turn.get("session_id") or "unknown")
        at = str(turn.get("at") or "")
        user_msg = str(turn.get("user") or "").strip()
        assistant_msg = str(turn.get("assistant") or "").strip()
        lines.append(f"[session={sid} date={at}]")
        lines.append(f"User: {user_msg}")
        if assistant_msg:
            lines.append(f"Assistant: {assistant_msg[:600]}")
        lines.append("")
    data = call_responses_json(
        system=EXTRACTION_SYSTEM,
        user="\n".join(lines),
        schema_name="memory_extraction",
        schema=EXTRACTION_SCHEMA,
        api_key=api_key,
        model=model,
        base_url=base_url,
    )
    out: list[ExtractedFact] = []
    for item in data.get("facts") or []:
        text = _clean_sentence(str(item.get("text") or ""))
        if not text or contains_secret(text):
            continue
        raw_topic = str(item.get("topic") or "facts/general")
        try:
            topic = normalize_topic(raw_topic)[:-3]
        except ValueError:
            topic = classify_topic(text)
        sid = str(item.get("session_id") or "").strip()
        source = sid if sid.startswith("session:") else f"session:{sid or 'unknown'}"
        added = str(item.get("added") or "")[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", added):
            added = today_iso()
        out.append(
            ExtractedFact(
                topic=topic,
                text=text,
                explicit=bool(item.get("explicit")),
                pin_to_index=bool(item.get("pin_to_index")) and len(text) <= 160,
                source=source,
                added=added,
            )
        )
    return out
