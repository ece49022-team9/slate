from slate.plain_text import for_speech
from slate.tasks.records import Approval, Moot, Outcome, Task

UNCONFIRMED = "Slate could not confirm it worked. Check before trying again."
REASONS = {
    "approval_expired": (
        "the OK it needed expired after two minutes, so nothing was done"
    ),
    "approval_denied": "you declined the OK it needed, so nothing was done",
    "approval_denied_partway": (
        "you declined the next OK it needed, so it stopped there after the steps "
        "you allowed"
    ),
    "approval_expired_partway": (
        "the next OK it needed was never given, so it stopped there after the "
        "steps you allowed"
    ),
    "approval_cancelled_partway": (
        "the next OK it needed was cancelled, so it stopped there after the steps "
        "you allowed"
    ),
    "approval_cancelled": "the OK it needed was cancelled, so nothing was done",
    "action_failed": "the action reported an error",
    "action_unobserved": "Slate could not see the action finish",
    "run_failed": "the agent stopped with an error",
    "no_answer": "it finished without a result",
    "tools_failed": "every step it tried failed",
    "refused_step": "it tried a step that a read-only task may not take",
    "no_report": "it never reported a checked result",
    "unverifiable_action": (
        "it ran a terminal command or script, and Slate can't check what those did"
    ),
    "action_unpaired": (
        "other steps ran at the same time, so Slate could not tell which result "
        "was the action's"
    ),
    "acted_then_failed": (
        "it stopped with an error after it was allowed to act, so part of it may "
        "already have happened. Check before trying again"
    ),
    "needs_input": "it needs more information from you",
}


def sentence(text: str) -> str:
    text = " ".join(for_speech(text).split()).strip()
    if text and text[-1] not in ".!?":
        text += "."
    return text


def failure(outcome: Outcome) -> str:
    if outcome.kind == "unverified" and outcome.reason in REASONS:
        reason = REASONS[outcome.reason]
        return sentence(reason[0].upper() + reason[1:]) + " " + UNCONFIRMED
    if outcome.kind == "unverified":
        return UNCONFIRMED
    if outcome.reason == "reported_failure" and outcome.summary:
        return sentence(outcome.summary)
    reason = REASONS.get(outcome.reason or "", "it failed")
    detail = f" {sentence(outcome.summary)}" if outcome.summary else ""
    if outcome.reason in ("approval_expired", "approval_denied", "approval_cancelled"):
        detail = ""
    return sentence(reason[0].upper() + reason[1:]) + detail


def acceptance(task: Task) -> str:
    return (
        f"Started in the background: {sentence(task.title)} "
        "I'll tell you when it's done."
    )


def scheduled(title: str, when: str) -> str:
    return f"Scheduled: {sentence(title)} It runs {when}."


def result(task: Task) -> str:
    outcome = task.outcome
    if outcome is None:
        raise ValueError(f"Task {task.id} has no outcome yet")
    name = sentence(task.title)
    lead = "Scheduled task" if task.kind == "scheduled" else "Background task"
    if outcome.kind == "finished":
        return f"{lead} done: {name} {sentence(outcome.summary)}".strip()
    if outcome.kind == "interrupted":
        return f"{lead} interrupted: {name} {sentence(outcome.summary)}".strip()
    if outcome.kind == "unverified":
        return f"{lead} not confirmed: {name} {failure(outcome)}"
    return f"{lead} failed: {name} {failure(outcome)}"


def turn_result(outcome: Outcome) -> str:
    if outcome.kind == "finished":
        return sentence(outcome.summary) or "Done."
    if outcome.reason == "unverifiable_action":
        return (
            "I ran it, but I could not confirm it: Slate can't check what a "
            "terminal command or script did. Check before trying again."
        )
    if outcome.kind == "unverified":
        reason = REASONS.get(outcome.reason or "")
        detail = f": {reason}" if reason else ""
        return sentence(f"I couldn't confirm that worked{detail}") + (
            " Check before trying again." if "Check before" not in detail else ""
        )
    return "That didn't work. " + failure(outcome)


def approval_question(approval: Approval, title: str | None = None) -> str:
    where = f" for {sentence(title)[:-1]}" if title else ""
    return (
        f"Slate needs your OK{where}: {sentence(approval.command)} "
        "Press approve on Slate to allow it, or decline it."
    )


def moot(record: Moot) -> str:
    what = sentence(record.command)[:-1] if record.command else "that request"
    return f"That answer came too late: {what} no longer applies, so nothing was done."
