import re
from dataclasses import dataclass, field
from typing import Literal

from slate.tasks.records import SUMMARY_LIMIT, Outcome

OWN_TOOLS = ("report_outcome", "start_background_task", "schedule_task")
AUTHORED = re.compile(
    r"terminal|execute|run_python|code|shell|process|write_file|patch|todo|memory"
)
DEVICE_TOOLS = (
    "execute_device_code",
    "device_set_orb",
    "device_show_text",
    "device_get_status",
)
AUXILIARY = (
    "memory",
    "todo",
    "todo_list",
    "skills_list",
    "skill_view",
    "session_search",
    "clarify",
    "web_extract",
)
BROWSER_VIEWS = (
    "browser_snapshot",
    "browser_vision",
    "browser_get_images",
    "browser_console",
    "browser_scroll",
    "browser_wait",
)
EVIDENCE_MIN = 6
REFUSALS = {"expired": "approval_expired", "denied": "approval_denied"}
SENTENCE_END = re.compile(r"[.!?](?= )")
VAGUE = {
    "true",
    "false",
    "null",
    "none",
    "success",
    "successful",
    "ok",
    "okay",
    "status",
    "error",
    "result",
    "done",
    "sent",
    "yes",
    "no",
    "message",
    "id",
    "the",
    "and",
    "was",
}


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
    tool: str | None = None
    crowded: bool = False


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
    started: list[str] = field(default_factory=list)
    running: int = 0

    def tool_started(self, tool: str = "") -> None:
        self.started.append(tool)
        self.running += 1
        if self.running > 1:
            for decision in self.decisions:
                if decision.completion is None and decision.state in (
                    "pending",
                    "approved",
                ):
                    decision.crowded = True

    def tried(self, name: str) -> bool:
        return any(tool.endswith(name) for tool in self.started)

    def tool_completed(self, tool: str, preview: str, error: bool) -> None:
        index = len(self.completions)
        self.completions.append(Completion(tool, preview or "", error))
        self.running = max(0, self.running - 1)
        for decision in self.decisions:
            if decision.state == "approved" and decision.completion is None:
                if not own(tool):
                    decision.completion = index
                    if decision.tool and decision.tool != tool:
                        decision.crowded = True
                break

    def approval_opened(
        self, request_id: str, command: str, tool: str | None = None
    ) -> None:
        if not any(each.request_id == request_id for each in self.decisions):
            self.decisions.append(
                Decision(
                    request_id,
                    command,
                    "pending",
                    tool=tool,
                    crowded=self.running > 1,
                )
            )

    def approval_closed(self, request_id: str, state: str) -> None:
        for decision in self.decisions:
            if decision.request_id == request_id and decision.state == "pending":
                decision.state = state

    def reopen(self, request_id: str, state: str) -> None:
        for decision in self.decisions:
            if decision.request_id == request_id:
                decision.state = state
                decision.completion = None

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


def authored(tool: str) -> bool:
    if tool.endswith(DEVICE_TOOLS):
        return False
    return bool(AUTHORED.search(tool.lower()))


def normal(text: str) -> str:
    return " ".join(re.sub(r"[\"'`\\]", "", text).lower().split())


def specific(needle: str) -> bool:
    words = [word for word in re.findall(r"[a-z0-9]+", needle) if word not in VAGUE]
    numbered = [word for word in words if any(c.isdigit() for c in word)]
    return len(needle) >= EVIDENCE_MIN and (len(words) >= 2 or bool(numbered))


def found(completion: Completion, needle: str) -> bool:
    return not completion.error and needle in normal(completion.preview)


def supported(
    trace: RunTrace, evidence: str, executed: list[Decision], before: int
) -> bool:
    needle = normal(evidence)
    if not specific(needle):
        return False
    if executed or not trace.read_only:
        return supported_for_action(trace, needle, executed, before)
    return any(
        found(each, needle) for each in trace.completions[:before] if not own(each.tool)
    )


def supported_for_action(
    trace: RunTrace, needle: str, executed: list[Decision], before: int
) -> bool:
    start = (executed[-1].completion or 0) if executed else 0
    return any(
        found(each, needle)
        for each in trace.completions[start:before]
        if not own(each.tool) and not authored(each.tool)
    )


def unverifiable(trace: RunTrace, executed: list[Decision]) -> bool:
    return any(
        decision.completion is not None
        and authored(trace.completions[decision.completion].tool)
        for decision in executed
    )


def clipped(text: str) -> str:
    text = " ".join(text.split())
    if len(text) <= SUMMARY_LIMIT:
        return text
    ends = [end.end() for end in SENTENCE_END.finditer(text[: SUMMARY_LIMIT + 1])]
    if ends and ends[-1] >= SUMMARY_LIMIT // 2:
        return text[: ends[-1]]
    return text[: SUMMARY_LIMIT - 3].rsplit(" ", 1)[0] + "..."


def judge(
    trace: RunTrace,
    *,
    status: str,
    answer: str = "",
    error: str = "",
) -> Outcome | None:
    if status != "completed" and trace.acted:
        return Outcome(
            kind="unverified",
            summary=clipped(error) if error else "",
            reason="acted_then_failed",
        )
    if status != "completed":
        return Outcome(
            kind="failed",
            summary=clipped(error) if error else "",
            reason="run_failed",
        )
    executed = [each for each in trace.decisions if each.state == "approved"]
    for decision in executed:
        if decision.crowded:
            return Outcome(kind="unverified", reason="action_unpaired")
        if decision.completion is None:
            return Outcome(kind="unverified", reason="action_unobserved")
        if trace.completions[decision.completion].error:
            return Outcome(
                kind="failed",
                summary=clipped(trace.completions[decision.completion].preview),
                reason="action_failed",
            )
    claim = trace.claims[-1] if trace.claims else None
    refused = [each for each in trace.decisions if each.state != "approved"]
    stopped = trace.decisions[-1] if trace.decisions else None
    if executed and not trace.read_only and stopped and stopped.state != "approved":
        return Outcome(
            kind="failed",
            summary=clipped(claim.summary) if claim else "",
            reason=REFUSALS.get(stopped.state, "approval_" + stopped.state)
            + "_partway",
        )
    if (
        refused
        and not executed
        and (not trace.read_only or claim is None or claim.status == "finished")
    ):
        last = refused[-1]
        if trace.read_only:
            return Outcome(
                kind="unverified",
                summary=clipped(claim.summary if claim else answer),
                reason="refused_step",
            )
        reason = REFUSALS.get(last.state, "approval_" + last.state)
        return Outcome(kind="failed", summary=clipped(last.command), reason=reason)
    if claim is not None:
        if claim.status == "failed":
            return Outcome(
                kind="failed", summary=clipped(claim.summary), reason="reported_failure"
            )
        if supported(trace, claim.evidence, executed, claim.after):
            return Outcome(
                kind="finished",
                summary=clipped(claim.summary),
                reason=None,
                evidence=claim.evidence[:300],
            )
        if trace.read_only and not trace.decisions:
            return Outcome(kind="finished", summary=clipped(claim.summary))
        return Outcome(
            kind="unverified",
            summary=clipped(claim.summary),
            reason="unverifiable_action"
            if unverifiable(trace, executed)
            else "no_evidence",
        )
    if executed:
        return Outcome(
            kind="unverified",
            reason="unverifiable_action"
            if unverifiable(trace, executed)
            else "no_report",
        )
    if not answer.strip():
        return Outcome(kind="failed", reason="no_answer")
    return None


def shortfall(trace: RunTrace) -> Outcome | None:
    claim = trace.claims[-1] if trace.claims else None
    if claim is not None:
        if claim.status == "failed":
            return Outcome(
                kind="failed", summary=clipped(claim.summary), reason="reported_failure"
            )
        return None
    work = [
        each
        for each in trace.completions
        if not own(each.tool) and not each.tool.endswith(AUXILIARY)
    ]
    primary = [each for each in work if not each.tool.endswith(DEVICE_TOOLS)]
    work = primary or work
    if not work:
        return None
    opened = [each for each in work if each.tool.endswith("browser_navigate")]
    blind = bool(opened) and all(each.error for each in opened)
    if any(
        not each.error and not (blind and each.tool.endswith(BROWSER_VIEWS))
        for each in work
    ):
        return None
    failed = [each for each in work if each.error] or work
    return Outcome(
        kind="failed", summary=clipped(failed[-1].preview), reason="tools_failed"
    )
