import asyncio
import logging
import math
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

import httpx

logger = logging.getLogger("slate.tasks.answers")
MODEL = "gpt-6-luna"
URL = "https://api.openai.com/v1/chat/completions"
SURE = 0.9
MODEL_SECONDS = 4.0
LONGEST = 120
YES = {
    "yes",
    "yeah",
    "yep",
    "yup",
    "approve",
    "approve it",
    "approved",
    "confirm",
    "confirm it",
    "confirmed",
    "go ahead",
    "yes go ahead",
    "do it",
    "yes do it",
}
NO = {
    "no",
    "nope",
    "no thanks",
    "cancel",
    "cancel it",
    "stop",
    "deny",
    "deny it",
    "decline",
    "decline it",
    "don't",
    "don't do it",
    "no don't",
    "no don't do it",
    "do not do it",
}
LEADING = (
    "okay",
    "ok",
    "um",
    "uh",
    "oh",
    "well",
    "hey slate",
    "slate",
)
TRAILING = ("please", "thanks", "thank you", "slate")
SYSTEM = (
    "Slate, a voice assistant, asked the user out loud for permission. Classify "
    "the user's spoken reply. Answer with exactly one word: yes if the reply "
    "clearly gives permission for exactly what was asked, no if it clearly "
    "refuses or says to stop or cancel, other for anything else, such as a "
    "question, a condition, a change to the request, a reply about something "
    "else, or words not addressed to Slate."
)
Choice = Literal["once", "deny"]
Classifier = Callable[[str, str], Awaitable[dict[str, float]]]
client: httpx.AsyncClient | None = None


@dataclass(frozen=True)
class Verdict:
    choice: Choice | None
    judged_by: Literal["phrase", "model"] | None
    confidence: float | None
    words: str

    @property
    def clear(self) -> bool:
        return self.choice is not None


def plain(words: str) -> str:
    said = " ".join(re.sub(r"[^a-z' ]+", " ", words.lower().replace("’", "'")).split())
    changed = True
    while changed and said:
        changed = False
        for lead in LEADING:
            if said.startswith(lead + " "):
                said = said[len(lead) + 1 :]
                changed = True
        for tail in TRAILING:
            if said.endswith(" " + tail):
                said = said[: -len(tail) - 1]
                changed = True
    return said


def phrase(words: str) -> Choice | None:
    said = plain(words)
    if said in YES:
        return "once"
    if said in NO:
        return "deny"
    return None


async def classify(question: str, words: str) -> dict[str, float]:
    global client
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        raise RuntimeError("slate.tasks.answers: OPENAI_API_KEY is not set")
    if client is None:
        client = httpx.AsyncClient(timeout=httpx.Timeout(MODEL_SECONDS))
    response = await client.post(
        URL,
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": MODEL,
            "reasoning_effort": "none",
            "max_completion_tokens": 16,
            "logprobs": True,
            "top_logprobs": 5,
            "messages": [
                {"role": "system", "content": SYSTEM},
                {
                    "role": "user",
                    "content": f"Slate asked: {question}\nThe user said: {words}",
                },
            ],
        },
    )
    response.raise_for_status()
    top = response.json()["choices"][0]["logprobs"]["content"][0]["top_logprobs"]
    found: dict[str, float] = {}
    for entry in top:
        label = entry["token"].strip().lower()
        if label in ("yes", "no", "other"):
            found[label] = found.get(label, 0.0) + math.exp(entry["logprob"])
    return {label: min(1.0, p) for label, p in found.items()}


async def judge(
    question: str,
    words: str,
    *,
    model: bool = True,
    classifier: Classifier | None = None,
) -> Verdict:
    words = " ".join(words.split())[:LONGEST]
    choice = phrase(words)
    if choice is not None:
        return Verdict(choice, "phrase", 1.0, words)
    if not model or not plain(words):
        return Verdict(None, None, None, words)
    try:
        async with asyncio.timeout(MODEL_SECONDS):
            found = await (classifier or classify)(question, words)
    except Exception as error:
        logger.warning(
            "slate.tasks.answers: could not judge %r, so it counts as unclear: %r",
            words[:60],
            error,
        )
        return Verdict(None, None, None, words)
    yes, no = found.get("yes", 0.0), found.get("no", 0.0)
    logger.info(
        "slate.tasks.answers: %r judged yes %.3f no %.3f other %.3f",
        words[:60],
        yes,
        no,
        found.get("other", 0.0),
    )
    if yes >= SURE:
        return Verdict("once", "model", yes, words)
    if no >= SURE:
        return Verdict("deny", "model", no, words)
    return Verdict(None, "model", max(yes, no), words)
