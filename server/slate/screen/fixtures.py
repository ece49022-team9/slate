from dataclasses import replace

from slate.screen import visual_fixtures as visuals
from slate.screen.screens import (
    ERROR,
    FOLLOW,
    FOLLOW_GUARD_MS,
    LISTEN,
    MUTE,
    RESPOND,
    TRANSCRIBE,
    Outcome,
    Scene,
)

EPOCH = 1796054040
BASE = Scene(epoch=EPOCH, battery=87)
WEATHER = {
    "kind": "weather",
    "place": "West Lafayette",
    "temp": 48,
    "sky": "partly_cloudy",
    "text": "Partly cloudy",
    "high": 51,
    "low": 38,
    "hours": [
        {"at": "5PM", "sky": "partly_cloudy", "temp": 47},
        {"at": "6PM", "sky": "rain", "temp": 45},
        {"at": "7PM", "sky": "rain", "temp": 43},
        {"at": "8PM", "sky": "cloudy", "temp": 41},
    ],
}
ANSWER = {
    "kind": "answer",
    "label": "Quick answer",
    "value": "8,849 m",
    "sub": "29,032 ft",
    "title": "Height of Mount Everest",
    "source": "Nepal and China survey, 2020",
}
LIST = {
    "kind": "list",
    "label": "Today, 3 events",
    "items": [
        {
            "lead": "5:00 PM",
            "title": "Senior design review",
            "sub": "EE 117",
            "tone": "info",
        },
        {
            "lead": "6:30 PM",
            "title": "Dinner with Shreya",
            "sub": "Mad Mushroom",
            "tone": "ok",
        },
        {
            "lead": "9:00 PM",
            "title": "Discrete math HW 9",
            "sub": "Due on Gradescope",
            "tone": "warn",
        },
    ],
}
TIMER = {
    "label": "Pasta timer",
    "total_s": 600,
    "remaining_s": 272,
    "rings_at": "4:04 PM",
}
TASK = {
    "kind": "task",
    "task_id": "t1",
    "title": "Table for 2, Friday",
    "steps": [
        {"text": "Searched 6 places", "state": "done"},
        {"text": "Checking Tavern 101", "state": "active"},
        {"text": "Book and confirm", "state": "todo"},
    ],
    "since": "3:51 PM",
}
CONFIRM = {
    "kind": "confirm",
    "action": "Send this text?",
    "to": "Mom",
    "body": "Running 10 minutes late, start dinner without me",
    "expires_in_s": 120,
    "remaining_s": 108,
}
GLANCE = {
    "weather": {"temp": 48, "sky": "cloudy", "text": "Cloudy, rain at 6"},
    "next": {"at": "5:00 PM", "title": "Senior design review"},
}
NOTE = "Gate B14 closes at 6:05 PM. Boarding group 3, seat 21C."
WINDOW_MS = 5000
QUESTION_WINDOW_MS = 8000
RING_MS = FOLLOW_GUARD_MS + WINDOW_MS
FOLLOW_SCENE = replace(BASE, state=FOLLOW, follow_ms=WINDOW_MS)

SCENES = {
    "01-idle": BASE,
    "02-idle-glance": replace(BASE, glance=GLANCE, battery=64, charging=True),
    "03-listening": replace(
        BASE,
        state=LISTEN,
        level=550,
        mic_live=True,
        live="What's the weather this evening",
    ),
    "04-mic-off": replace(BASE, state=MUTE),
    "05-thinking": replace(BASE, state=TRANSCRIBE, live="Checking the forecast"),
    "06-speaking": replace(
        BASE, state=RESPOND, level=400, asked="what's on my calendar"
    ),
    "07-note": replace(BASE, state=RESPOND, level=300, content="note", note=NOTE),
    "08-card-weather": replace(
        BASE, state=RESPOND, level=350, content="card", card=WEATHER
    ),
    "09-card-timer": replace(BASE, content="card", card={"kind": "timer"}, timer=TIMER),
    "10-card-list": replace(BASE, state=RESPOND, level=300, content="card", card=LIST),
    "11-card-answer": replace(
        BASE, state=RESPOND, level=350, content="card", card=ANSWER
    ),
    "12-confirm": replace(
        BASE, state=LISTEN, level=150, mic_live=True, content="card", card=CONFIRM
    ),
    "13-background": replace(BASE, content="card", card=TASK, tasks=1),
    "14-completed": replace(
        BASE,
        content="outcome",
        outcome=Outcome(
            "completed",
            "Reminder set",
            "Call the dentist",
            "Tue, Dec 1 at 9:00 AM. I will ring here and on your phone.",
            "Added to Google Calendar",
            True,
        ),
    ),
    "15-unsuccessful": replace(
        BASE,
        content="outcome",
        outcome=Outcome(
            "unsuccessful",
            "Bill not paid",
            "Duke Energy, $84.12",
            "The card was declined. Nothing was charged.",
            'Say "try again" to retry',
        ),
    ),
    "16-unable": replace(
        BASE,
        content="outcome",
        outcome=Outcome(
            "unable_to_continue",
            "Needs you",
            "Sign in to Chase again",
            "Your Chase sign-in expired, so I stopped before paying.",
            "Reconnect it in the Slate app",
        ),
    ),
    "17-interrupted": replace(
        BASE, link="no_wifi", content="outcome", outcome=Outcome("interrupted")
    ),
    "18-offline": replace(BASE, link="no_wifi"),
    "19-offline-strip": replace(
        BASE, link="no_wifi", content="card", card={"kind": "timer"}, timer=TIMER
    ),
    "20-cloud-down": replace(BASE, link="no_cloud"),
    "25-error": replace(BASE, state=ERROR),
    "26-completed-default": replace(
        BASE, content="outcome", outcome=Outcome("completed")
    ),
    "27-listening-empty": replace(BASE, state=LISTEN, mic_live=True),
    "21-approval": replace(
        BASE, approval=True, note="Send Mom: Running 10 minutes late"
    ),
    "21b-approval-voice": replace(
        BASE,
        state=FOLLOW,
        approval=True,
        approval_voice=True,
        note="Send Mom: Running 10 minutes late",
    ),
    "22-pairing": replace(BASE, link="no_wifi", pairing=482913),
    "28-set-orb": replace(BASE, color=0xFF8000, radius=45.0),
    "29-idle-no-status": Scene(),
    "30-timer-pill-speaking": replace(BASE, state=RESPOND, timer=TIMER),
    "50-follow-0": FOLLOW_SCENE,
    "51-follow-50": replace(FOLLOW_SCENE, follow_elapsed=RING_MS // 2),
    "52-follow-90": replace(FOLLOW_SCENE, follow_elapsed=RING_MS * 9 // 10),
    "53-follow-ended": replace(FOLLOW_SCENE, follow_elapsed=RING_MS),
    "54-follow-question": replace(
        FOLLOW_SCENE, follow_ms=QUESTION_WINDOW_MS, follow_elapsed=1234
    ),
    "55-follow-card": replace(
        FOLLOW_SCENE,
        follow_elapsed=RING_MS // 4,
        content="card",
        card=ANSWER,
        outcome=Outcome("completed"),
    ),
    "56-hint-hold": replace(BASE, hint="hold_to_talk"),
    "57-hint-unmute": replace(BASE, state=MUTE, hint="double_to_unmute"),
    "58-hint-offline": replace(BASE, link="no_wifi", hint="offline"),
    "59-hint-card": replace(
        BASE, content="card", card=ANSWER, hint="hold_to_talk", hint_elapsed=1999
    ),
    "60-hint-unmute-card": replace(
        BASE, state=MUTE, content="note", note=NOTE, hint="double_to_unmute"
    ),
    "61-hint-expired": replace(BASE, hint="hold_to_talk", hint_elapsed=2000),
    "62-hint-power-off": replace(BASE, state=LISTEN, mic_live=True, hint="power_off"),
    "63-hint-not-approved": replace(BASE, hint="not_approved"),
    "64-hint-power-off-card": replace(
        BASE, content="card", card=ANSWER, hint="power_off", hint_elapsed=500
    ),
    "65-hint-release-to-approve": replace(
        BASE,
        approval=True,
        note="Send Mom: Running 10 minutes late",
        hint="release_to_approve",
    ),
    "66-hint-setup": replace(BASE, hint="setup"),
    "v01-chart-week": replace(
        BASE, state=RESPOND, level=300, content="card", card=visuals.STOCK_WEEK
    ),
    "v02-chart-day": replace(BASE, content="card", card=visuals.STOCK_DAY),
    "v03-chart-bars": replace(BASE, content="card", card=visuals.BARS),
    "v04-stat": replace(
        BASE, state=RESPOND, level=300, content="card", card=visuals.STAT
    ),
    "v05-score-live": replace(
        BASE, state=RESPOND, level=300, content="card", card=visuals.SCORE_LIVE
    ),
    "v06-score-pre": replace(BASE, content="card", card=visuals.SCORE_PRE),
    "v07-table": replace(BASE, content="card", card=visuals.TABLE),
    "v08-watchlist": replace(BASE, content="card", card=visuals.WATCHLIST),
    "v09-photo": replace(
        BASE, state=RESPOND, level=300, content="card", card=visuals.photo_card()
    ),
    "v10-pixel-art": replace(BASE, content="card", card=visuals.art_card()),
    "v11-pixel-art-blink": replace(BASE, content="card", card=visuals.art_card(800)),
    "v12-chart-offline": replace(
        BASE, link="no_wifi", content="card", card=visuals.STOCK_WEEK
    ),
}
