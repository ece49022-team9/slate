import re
from dataclasses import dataclass, field
from typing import Literal

from slate.tasks.records import SUMMARY_LIMIT, Outcome

OWN_TOOLS = ("report_outcome", "start_background_task", "schedule_task")
EVIDENCE_MIN = 6


@dataclass
class Completion:
    tool: str
    preview: str
    error: bool


@dataclass
class Decision:
    request_id: str
    command: str
    state: str
    completion: int | None = None


@dataclass
class Claim:
    status: Literal["finished", "failed"]
    summary: str
    evidence: str
    after: int


@dataclass
class RunTrace:
    read_only: bool = False
    completions: list[Completion] = field(default_factory=list)
    decisions: list[Decision] = field(default_factory=list)
    claims: list[Claim] = field(default_factory=list)
    accepted: list[str] = field(default_factory=list)
    scheduled: list[str] = field(default_factory=list)
    started: int = 0

    def tool_started(self) -> None:
        self.started += 1

    def tool_completed(self, tool: str, preview: str, error: bool) -> None:
        index = len(self.completions)
        self.completions.append(Completion(tool, preview or "", error))
        for decision in self.decisions:
            if decision.state == "approved" and decision.completion is None:
                if not own(tool):
                    decision.completion = index
                break

    def approval_opened(self, request_id: str, command: str) -> None:
        if not any(each.request_id == request_id for each in self.decisions):
            self.decisions.append(Decision(request_id, command, "pending"))

    def approval_closed(self, request_id: str, state: str) -> None:
        for decision in self.decisions:
            if decision.request_id == request_id and decision.state == "pending":
                decision.state = state

    def claim(self, status: str, summary: str, evidence: str) -> None:
        if status not in ("finished", "failed"):
            raise ValueError("status must be finished or failed")
        self.claims.append(Claim(status, summary, evidence, len(self.completions)))

    @property
    def acted(self) -> bool:
        return any(decision.state == "approved" for decision in self.decisions)

    @property
    def sensitive(self) -> bool:
        return bool(self.decisions)


def own(tool: str) -> bool:
    return any(tool.endswith(name) for name in OWN_TOOLS)


def normal(text: str) -> str:
    return " ".join(re.sub(r"[\"'`]", "", text).lower().split())


def supported(trace: RunTrace, evidence: str, since: int, before: int) -> bool:
    needle = normal(evidence)
    if len(needle) < EVIDENCE_MIN:
        return False
    for index in range(since, min(before, len(trace.completions))):
        completion = trace.completions[index]
        if completion.error or own(completion.tool):
            continue
        if needle in normal(completion.preview):
            return True
    return False


def clipped(text: str) -> str:
    text = " ".join(text.split())
    if len(text) <= SUMMARY_LIMIT:
        return text
    return text[: SUMMARY_LIMIT - 3].rsplit(" ", 1)[0] + "..."


def judge(
    trace: RunTrace,
    *,
    status: str,
    answer: str = "",
    error: str = "",
) -> Outcome | None:
    if status != "completed":
        return Outcome(
            kind="failed",
            summary=clipped(error) if error else "",
            reason="run_failed",
        )
    executed = [each for each in trace.decisions if each.state == "approved"]
    for decision in executed:
        if decision.completion is None:
            return Outcome(kind="unverified", reason="action_unobserved")
        if trace.completions[decision.completion].error:
            return Outcome(
                kind="failed",
                summary=clipped(trace.completions[decision.completion].preview),
                reason="action_failed",
            )
    since = max((each.completion or 0 for each in executed), default=0)
    claim = trace.claims[-1] if trace.claims else None
    refused = [each for each in trace.decisions if each.state != "approved"]
    if (
        refused
        and not executed
        and not trace.read_only
        and (claim is None or claim.status == "finished")
    ):
        last = refused[-1]
        reason = {
            "expired": "approval_expired",
            "denied": "approval_denied",
        }.get(last.state, "approval_" + last.state)
        return Outcome(kind="failed", summary=clipped(last.command), reason=reason)
    if claim is not None:
        if claim.status == "failed":
            return Outcome(
                kind="failed", summary=clipped(claim.summary), reason="reported_failure"
            )
        if supported(trace, claim.evidence, since, claim.after):
            return Outcome(
                kind="finished",
                summary=clipped(claim.summary),
                reason=None,
                evidence=claim.evidence[:300],
            )
        return Outcome(
            kind="unverified", summary=clipped(claim.summary), reason="no_evidence"
        )
    if executed:
        return Outcome(kind="unverified", reason="no_report")
    if not answer.strip():
        return Outcome(kind="failed", reason="no_answer")
    return None
