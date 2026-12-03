import re
from urllib.parse import urlsplit

from slate.plain_text import for_speech
from slate.tasks.records import Approval, Moot, Outcome, Task, TurnRecord

ANSWER_HINT = "Say yes or hold the button."
ASK_AGAIN = "Sorry, was that a yes or a no?"
LEFT_ON_SCREEN = (
    "I'll leave it on the screen. Hold the button to approve it, or press it "
    "to decline."
)
JUST_CHANGED = "That request just changed."
APPROVED = "Okay, going ahead."
DECLINED = "Okay, I won't."
CLICK = re.compile(
    r'^Click "(?P<label>[^"]*)" on (?P<url>\S+?)(?:, which may (?P<why>.+))?$'
)
PAYMENT_PAGE = re.compile(r"^Submit a checkout or payment page \((?P<url>[^)]*)\)$")
FORM = re.compile(r"^Submit a form on (?P<url>\S+)$")
SEND_TO = re.compile(r"^Send a message to (?P<who>.+)$")
EMAIL = re.compile(
    r"^Send email to (?P<who>.+?): (?P<subject>.+?)(?:\. It says (?P<summary>.+))?$"
)
CALENDAR = re.compile(r"^(?P<verb>Add|Change|Delete) calendar event (?P<rest>.+)$")
EMAIL_STAKES = "This sends it as you."
INVITE_STAKES = "Google emails the invitation as you."
CALENDAR_STAKES = "This changes your calendar."
RUN = re.compile(r"^(?P<verb>Run|Use) (?P<name>.+?)(?:, which may (?P<why>.+))?$")
SPENDS = re.compile(
    r"\b(spend|money|pay|payment|purchase|buy|checkout|check out|order|card|bill|"
    r"subscribe|donate|book)\b",
    re.IGNORECASE,
)
SENDS = re.compile(
    r"\b(send|message|email|e-mail|post|reply|tweet|dm|text|share|invite|comment|"
    r"forward)\b",
    re.IGNORECASE,
)
UNCONFIRMED = "Slate could not confirm it worked. Check before trying again."
HANDOFF = "This will take a bit. I'll tell you when it's done."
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


TURN_REASONS = ("approval_restart", "turn_restart", "turn_restart_after_action")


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
    if outcome.kind == "interrupted" and outcome.reason in TURN_REASONS:
        return f"Your request was interrupted: {name} {sentence(outcome.summary)}"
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


def site(url: str) -> str:
    url = url.strip().rstrip(".,")
    host = urlsplit(url if "//" in url else "//" + url).hostname or ""
    return host.removeprefix("www.")


def label_words(label: str) -> str:
    words = " ".join(label.split())
    half = words.split(" ")
    if len(half) % 2 == 0 and half[: len(half) // 2] == half[len(half) // 2 :]:
        words = " ".join(half[: len(half) // 2])
    return words


def stakes(command: str) -> str:
    if SPENDS.search(command):
        return "This may spend your money."
    if SENDS.search(command):
        return "This sends it as you."
    return "It may change something."


def approval_parts(command: str) -> tuple[str, str, str]:
    command = " ".join(command.split()).rstrip(".")
    if match := CLICK.match(command):
        label = label_words(match["label"]) or "a button"
        return f"click {label}", site(match["url"]), stakes(command)
    if match := PAYMENT_PAGE.match(command):
        return "submit a payment page", site(match["url"]), stakes(command)
    if match := FORM.match(command):
        return "submit a form", site(match["url"]), stakes(command)
    if command == "Enter a payment card number":
        return "enter your payment card number", "", stakes(command)
    if match := EMAIL.match(command):
        action = f"email {match['who']}, subject {match['subject']}"
        if summary := match["summary"]:
            action += f", saying {summary[:1].lower()}{summary[1:]}"
        return action, "", EMAIL_STAKES
    if match := CALENDAR.match(command):
        action = f"{match['verb'].lower()} the calendar event {match['rest']}"
        risk = INVITE_STAKES if ", inviting " in command else CALENDAR_STAKES
        return action, "", risk
    if match := SEND_TO.match(command):
        return f"send a message to {match['who']}", "", stakes(command)
    if match := RUN.match(command):
        return f"{match['verb'].lower()} {match['name']}", "", stakes(command)
    action = command[:1].lower() + command[1:] if command else "do something"
    return action, "", stakes(command)


def question_for(command: str) -> str:
    action, where, risk = approval_parts(command)
    on = f" on {where}" if where else ""
    return for_speech(f"Slate wants to {action}{on}. {risk} Yes or no?")


def approval_question(approval: Approval, title: str | None = None) -> str:
    return question_for(approval.command)


def approval_screen(approval: Approval) -> str:
    return f"{approval_question(approval)} {ANSWER_HINT}"


def interrupted(cause: str, command: str, acted: bool) -> Outcome:
    if command and not acted:
        risky = SENDS.search(command) or SPENDS.search(command)
        nothing = "nothing was sent or paid" if risky else "nothing was done"
        action, where, _ = approval_parts(command)
        on = f" on {where}" if where else ""
        summary = (
            f"{cause} while it waited for your OK to {action}{on}, so {nothing}. "
            "Ask me again if you still want it."
        )
        reason = "approval_restart"
    elif acted:
        summary = (
            f"{cause} after it had started making changes, so some of it may already "
            "have happened. Check before trying again."
        )
        reason = "turn_restart_after_action"
    else:
        summary = f"{cause} before it finished. Ask me again if you still want it."
        reason = "turn_restart"
    return Outcome(kind="interrupted", summary=summary[:600], reason=reason)


def interrupted_turn(record: TurnRecord, cause: str) -> Outcome:
    return interrupted(cause, record.command if record.approval else "", record.acted)


def moot(record: Moot) -> str:
    what = sentence(record.command)[:-1] if record.command else "that request"
    return f"That answer came too late: {what} no longer applies, so nothing was done."
