from dataclasses import dataclass, field
from datetime import UTC, datetime

from slate.screen import assets, eyes
from slate.screen.draw import Canvas, F, H, W, from24, hex565, scale565

PALETTE = {
    "bg": "#000000",
    "surface": "#12161D",
    "surface_line": "#232A35",
    "text": "#F2F4F7",
    "text2": "#A3ACBA",
    "text3": "#636D7C",
    "idle": "#E9EDF3",
    "listen": "#2FD3E8",
    "think": "#9B7BFF",
    "speak": "#FFC13B",
    "follow": "#8AB4FF",
    "done": "#3DDC84",
    "fail": "#FF5A5F",
    "stuck": "#FF9F1C",
    "interrupt": "#8C96A8",
    "offline": "#59616E",
    "danger_bg": "#3A1215",
    "track": "#2A313C",
}
C = {key: hex565(value) for key, value in PALETTE.items()}
WEATHER_COLORS = {role: hex565(value) for role, value in assets.WEATHER_COLORS.items()}

STATUS_H = 24
MARGIN = 8
STAGE = {"cx": 119, "cy": 132, "scale": 1.3, "cap": 77, "symbol": 40, "eyes": 256}
STAGE_WORD_TOP = 226
STAGE_SUB_TOP = 250
SUB_STEP = 20
RAIL = {"cx": 52, "cy": 75, "scale": 0.8, "cap": 49, "symbol": 24, "eyes": 320}
RAIL_WORD_X = 108
CARD = {"x": 8, "y": 128, "w": 224, "h": 184}
GLANCE_X = 12
LIST_STEP = 48
STRIP_CARD_H = H - 30 - CARD["y"] - 4
PAD = 12
STRIP_H = 26
RING = 3
DEGREE = assets.DEGREE

IDLE, LISTEN, MUTE, TRANSCRIBE, RESPOND, ERROR, FOLLOW = range(7)
FOLLOW_GUARD_MS = 300
HINT_MS = 2000
HINTS = [
    "",
    "hold_to_talk",
    "double_to_unmute",
    "offline",
    "power_off",
    "not_approved",
    "release_to_approve",
    "setup",
]
HINT_TEXT = {
    "hold_to_talk": "Hold to talk",
    "double_to_unmute": "Double press to unmute",
    "offline": "No connection",
    "power_off": "Release to stay on",
    "not_approved": "Not approved",
    "release_to_approve": "Release to approve",
    "setup": "Keep holding for setup",
}

LOOKS = {
    "idle": ("READY", "idle", None),
    "listen": ("LISTENING", "listen", None),
    "think": ("THINKING", "think", None),
    "speak": ("SPEAKING", "speak", None),
    "follow": ("GO AHEAD", "follow", None),
    "error": ("ERROR", "stuck", "bang"),
    "done": ("DONE", "done", "check"),
    "fail": ("DIDN'T WORK", "fail", "x"),
    "stuck": ("CAN'T CONTINUE", "stuck", "bang"),
    "interrupt": ("INTERRUPTED", "interrupt", "wifi_off"),
    "offline": ("NO WI-FI", "offline", None),
    "cloud": ("CAN'T REACH SLATE", "stuck", None),
    "muted": ("MIC OFF", "text2", None),
    "confirm": ("CONFIRM?", "listen", None),
    "pairing": ("PAIRING", "listen", None),
}
WORD_COLORS = {"offline": "fail"}
STATE_LOOKS = {
    IDLE: "idle",
    LISTEN: "listen",
    MUTE: "muted",
    TRANSCRIBE: "think",
    RESPOND: "speak",
    ERROR: "error",
    FOLLOW: "follow",
}
OUTCOME_LOOKS = {
    "completed": "done",
    "unsuccessful": "fail",
    "unable_to_continue": "stuck",
    "interrupted": "interrupt",
}
OUTCOME_TEXT = {
    "completed": ("COMPLETED", "All done", "", "Ask me for something new"),
    "unsuccessful": ("DIDN'T WORK", "That didn't work", "", 'Say "try again" to retry'),
    "unable_to_continue": ("NEEDS YOU", "I can't continue", "", "Check the Slate app"),
    "interrupted": (
        "CONNECTION DROPPED",
        "Request stopped",
        "The connection dropped before this finished, so it may not be done.",
        "Check the Slate app",
    ),
}
TONES = {"info": "think", "ok": "done", "warn": "stuck"}


@dataclass
class Outcome:
    kind: str = "none"
    label: str = ""
    title: str = ""
    detail: str = ""
    footer: str = ""
    verified: bool = False


@dataclass
class Scene:
    state: int = IDLE
    link: str = "online"
    mic_live: bool = False
    color: int | None = None
    radius: float = 27.0
    frame: int = 30
    level: int = 0
    epoch: int | None = None
    wifi: int = 3
    battery: int = -1
    charging: bool = False
    live: str = ""
    asked: str = ""
    pairing: int | None = None
    approval: bool = False
    approval_voice: bool = False
    eye_from: str = ""
    eye_since: int = 100
    expression: str = ""
    content: str = ""
    note: str = ""
    outcome: Outcome = field(default_factory=Outcome)
    card: dict | None = None
    glance: dict | None = None
    timer: dict | None = None
    tasks: int = 0
    follow_ms: int = 0
    follow_elapsed: int = 0
    hint: str = ""
    hint_elapsed: int = 0


DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MONTHS = [
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
]


def clock_strings(epoch: int | None) -> tuple[str, str, str]:
    if epoch is None:
        return "", "", ""
    moment = datetime.fromtimestamp(epoch, UTC)
    hour = moment.hour % 12 or 12
    meridiem = "AM" if moment.hour < 12 else "PM"
    date = f"{DAYS[moment.weekday()]}, {MONTHS[moment.month - 1]} {moment.day}"
    return f"{hour}:{moment.minute:02d}", meridiem, date


def fonts():
    return assets.fonts()


def icons():
    return assets.icons()


def fit(font, text: str, width: int) -> str:
    if font.width(text) <= width:
        return text
    while text and font.width(text + "...") > width:
        text = text[:-1]
    return text.rstrip(" ") + "..."


def fit_tail(font, text: str, width: int) -> str:
    if font.width(text) <= width:
        return text
    while text and font.width("..." + text) > width:
        text = text[1:]
    return "..." + text.lstrip(" ")


def wrap(font, text: str, width: int, max_lines: int) -> list[str]:
    lines: list[str] = []
    current = ""
    for word in text.split(" "):
        trial = word if not current else current + " " + word
        if font.width(trial) <= width:
            current = trial
            continue
        if current:
            lines.append(current)
        current = word
        while font.width(current) > width:
            cut = len(current)
            while cut > 1 and font.width(current[:cut]) > width:
                cut -= 1
            lines.append(current[:cut])
            current = current[cut:]
    if current:
        lines.append(current)
    if max_lines and len(lines) > max_lines:
        lines = lines[:max_lines]
        last = lines[-1]
        while last and font.width(last + "...") > width:
            last = last[:-1]
        lines[-1] = last.rstrip(" ") + "..."
    return lines


def line_step(font, gap: int) -> int:
    return font.size + gap + 2


def paragraph(cv, font, x, y, text, width, color, max_lines, gap=3) -> int:
    lines = wrap(font, text, width, max_lines)
    for i, line in enumerate(lines):
        cv.text(font, x, y + i * line_step(font, gap), line, color)
    return y + len(lines) * line_step(font, gap)


def center(cv, font, cx, top, text, color):
    cv.text(font, cx - font.width(text) // 2, top, text, color)


def right(cv, font, edge, top, text, color):
    cv.text(font, edge - font.width(text), top, text, color)


def breathing_radius(base: float, frame: int, level: int):
    wave = F(assets.breath_table()[frame % 120])
    return F(F(F(base) + F(5.0) * wave) + F(11.0) * F(F(level) / F(1000.0)))


def status_bar(cv, scene: Scene, show_time: bool = True):
    fs = fonts()
    ic = icons()
    top = 5
    clock, meridiem, _ = clock_strings(scene.epoch)
    has_pill = bool(scene.timer) or scene.tasks > 0
    time_shown = show_time and bool(clock) and not has_pill
    if time_shown:
        cv.text(fs["status"], MARGIN + 2, top, f"{clock} {meridiem}", C["text2"])
    x = W - MARGIN
    if scene.battery >= 0:
        battery = ic["battery"]
        x -= battery.width
        low = scene.battery <= 15 and not scene.charging
        cv.icon(x, 7, battery, {0: C["text2"]})
        level = (17 * scene.battery + 50) // 100
        if level:
            cv.rrect(x + 2, 9, level, 7, 19, C["fail"] if low else C["text2"])
        if scene.charging:
            cv.icon(x, 7, battery, {7: C["speak"]})
        label = f"{scene.battery}%"
        x -= 4 + fs["status"].width(label)
        cv.text(fs["status"], x, top, label, C["text2"])
        x -= 12
    wifi = ic["wifi_16"]
    x -= wifi.width
    if scene.link == "no_wifi":
        colors = {0: C["text3"], 1: C["text3"], 2: C["text3"], 9: C["fail"]}
    else:
        bars = scene.wifi
        colors = {
            0: C["text2"],
            1: C["text2"] if bars >= 2 else C["text3"],
            2: C["text2"] if bars >= 3 else C["text3"],
        }
    cv.icon(x, 6, wifi, colors)
    x -= 12
    mic = ic["mic"]
    x -= mic.width
    if scene.state == MUTE:
        cv.icon(x, 5, mic, {1: C["text2"], 9: C["fail"]})
    else:
        cv.icon(x, 5, mic, {0: C["text2"]})
    pill = None
    if scene.timer:
        pill = (C["speak"], f"Timer {clock_text(scene.timer['remaining_s'])}")
    elif scene.tasks:
        pill = (
            C["think"],
            f"{scene.tasks} task{'s' if scene.tasks > 1 else ''} running",
        )
    if pill:
        dot, text = pill
        w = fs["small"].width(text) + 22
        px = MARGIN + 2
        cv.rrect(px, 4, w, 17, 136, C["surface_line"])
        cv.rrect(px + 8, 10, 5, 5, 40, dot)
        cv.text(fs["small"], px + 17, 5, text, C["text"])
    cv.mark("status", 0, 0, W, STATUS_H)


def clock_text(seconds: int) -> str:
    if seconds >= 3600:
        return f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"
    return f"{seconds // 60}:{seconds % 60:02d}"


def look_of(name: str):
    word, color_key, symbol = LOOKS[name]
    return word, C[color_key], symbol, C[WORD_COLORS.get(name, color_key)]


def draw_orb(cv, layout, scene: Scene, name: str, ring=None, hollow=False, dim=1.0):
    _, color, _, _ = look_of(name)
    orb_color = from24(scene.color) if scene.color is not None else color
    level = scene.level if scene.state in (LISTEN, RESPOND) else 0
    asleep = eyes.expression_for(name, scene.eye_since, scene.expression) == "asleep"
    radius = breathing_radius(
        scene.radius, scene.frame // 2 if asleep else scene.frame, level
    )
    core, half, scale = cv.orb(
        layout["cx"],
        layout["cy"],
        orb_color,
        radius,
        F(layout["scale"]),
        layout["cap"],
        hollow=hollow,
        dim=F(dim),
    )
    if ring:
        ring(cv, layout, core, scale)
    look = eyes.state(
        name, scene.eye_from, scene.eye_since, scene.frame, level, scene.expression
    )
    tint = color if hollow else scale565(orb_color, 12)
    r16 = int(F(core) * F(16))
    size16 = r16 * layout["eyes"] // 256
    for x0, y0, alpha in eyes.masks(look, r16, size16, layout["cx"], layout["cy"]):
        cv.blend(x0, y0, alpha, 15, tint)


def state_word(cv, cx, top, word, color, width):
    font = fonts()["pixel"]
    if font.width(word) <= width:
        center(cv, font, cx, top, word, color)
        return
    for i, line in enumerate(wrap(font, word, width, 2)):
        center(cv, font, cx, top + i * 16, line, color)


def thinking_ring(frame: int):
    def draw(cv, layout, core, scale):
        cv.arc(
            layout["cx"],
            layout["cy"],
            F(core + F(F(9.0) * scale)),
            F(F(3.2) * scale),
            (frame * 144) % 5760,
            1920,
            C["think"],
            assets.atan_table(),
            tail=True,
        )

    return draw


def joining_ring(frame: int):
    def draw(cv, layout, core, scale):
        cv.arc(
            layout["cx"],
            layout["cy"],
            F(core + F(F(9.0) * scale)),
            F(F(2.6) * scale),
            (frame * 96) % 5760,
            5760,
            C["think"],
            assets.atan_table(),
            tail=False,
            dashes=12,
        )

    return draw


def progress_ring(remaining: int, total: int):
    def draw(cv, layout, core, scale):
        radius = F(core + F(F(10.0) * scale))
        thickness = F(F(3.0) * scale)
        table = assets.atan_table()
        cv.arc(
            layout["cx"],
            layout["cy"],
            radius,
            thickness,
            -1440,
            5760,
            C["track"],
            table,
            False,
        )
        sweep = (5760 * remaining) // max(total, 1)
        if sweep:
            cv.arc(
                layout["cx"],
                layout["cy"],
                radius,
                thickness,
                -1440,
                sweep,
                C["speak"],
                table,
                False,
            )

    return draw


def hint_text(scene: Scene) -> str:
    if scene.hint and scene.hint_elapsed < HINT_MS:
        return HINT_TEXT[scene.hint]
    return ""


def follow_ring(scene: Scene):
    total = FOLLOW_GUARD_MS + scene.follow_ms
    remaining = max(0, total - max(0, scene.follow_elapsed))

    def draw(cv, layout, core, scale):
        sweep = (5760 * remaining) // max(total, 1)
        if sweep:
            cv.arc(
                layout["cx"],
                layout["cy"],
                F(core + F(F(9.0) * scale)),
                F(F(2.0) * scale),
                -1440,
                sweep,
                C["follow"],
                assets.atan_table(),
                tail=False,
            )

    return draw


def stage(cv, scene: Scene, name: str, sub: str, sub2: str = "", sub_color=None, **orb):
    fs = fonts()
    hint = hint_text(scene)
    if hint:
        sub, sub2, sub_color = hint, "", C["text"]
    word, _, _, word_color = look_of(name)
    draw_orb(cv, STAGE, scene, name, **orb)
    state_word(cv, W // 2, STAGE_WORD_TOP, word, word_color, W - 2 * MARGIN)
    top = STAGE_SUB_TOP
    if sub:
        for line in wrap(fs["body"], sub, W - 2 * MARGIN, 2):
            center(cv, fs["body"], W // 2, top, line, sub_color or C["text2"])
            top += SUB_STEP
    if sub2:
        center(cv, fs["small"], W // 2, top + 4, sub2, C["text3"])


def rail(cv, scene: Scene, name: str, word: str | None = None, ring=None):
    w, _, _, word_color = look_of(name)
    draw_orb(cv, RAIL, scene, name, ring=ring)
    hint = hint_text(scene)
    if hint:
        word, word_color = hint.upper(), C["text"]
    font = fonts()["pixel"]
    width = W - MARGIN - RAIL_WORD_X
    lines = wrap(font, word or w, width, 2)
    top = RAIL["cy"] - 8 * len(lines)
    for i, line in enumerate(lines):
        cv.text(font, RAIL_WORD_X, top + 16 * i, line, word_color)


def card_frame(cv, label: str, height: int, accent=None, reserve: int = 0):
    x0, y0, w0 = CARD["x"], CARD["y"], CARD["w"]
    cv.rrect(x0, y0, w0, height, 160, C["surface_line"])
    cv.rrect(x0 + 1, y0 + 1, w0 - 2, height - 2, 144, C["surface"])
    cv.mark("card", x0, y0, w0, height)
    x, y = x0 + PAD, y0 + PAD
    font = fonts()["label"]
    width = w0 - 2 * PAD
    if accent is not None:
        cv.rrect(x, y + 2, 7, 7, 56, accent)
        cv.text(font, x + 12, y, fit(font, label, width - 12 - reserve), C["text2"])
    else:
        cv.text(font, x, y, fit(font, label, width - reserve), C["text2"])
    return x, y + 20, width, y0 + height - PAD - 14


def asked_line(asked: str) -> str:
    return f'You asked: "{asked}"' if asked else ""


def live_quote(text: str) -> str:
    return f'"{text}"'


def stage_screen(cv, scene: Scene):
    fs = fonts()
    width = W - 2 * MARGIN
    if scene.link == "no_wifi":
        stage(
            cv,
            scene,
            "offline",
            "Reconnecting to Wi-Fi",
            "Change Wi-Fi in Slate Console",
            dim=0.8,
        )
        return
    if scene.state == IDLE and scene.link == "no_cloud":
        stage(
            cv,
            scene,
            "cloud",
            "Slate's server isn't answering",
            "Wi-Fi is fine. Retrying",
            dim=0.7,
        )
        return
    if scene.state == LISTEN:
        if scene.live:
            text = fit_tail(fs["body"], scene.live, width - 2 * fs["body"].width('"'))
            stage(cv, scene, "listen", live_quote(text), sub_color=C["text"])
        else:
            stage(cv, scene, "listen", "I'm listening")
    elif scene.state == MUTE:
        stage(
            cv,
            scene,
            "muted",
            "Microphone is off",
            "Double press to turn it on",
            hollow=True,
        )
    elif scene.state == TRANSCRIBE:
        stage(
            cv,
            scene,
            "think",
            fit(fs["body"], scene.live or "Working on it", width),
            ring=thinking_ring(scene.frame),
        )
    elif scene.state == RESPOND:
        stage(cv, scene, "speak", asked_line(scene.asked))
    elif scene.state == ERROR:
        stage(
            cv, scene, "error", "Something went wrong", "Hold the button to try again"
        )
    elif scene.state == FOLLOW:
        stage(
            cv,
            scene,
            "follow",
            "Ask a follow-up",
            'No need to say "Hey Slate"',
            ring=follow_ring(scene),
        )
    else:
        stage(cv, scene, "idle", 'Say "Hey Slate"', "or hold the button")


def content_look(scene: Scene) -> str:
    if scene.state == FOLLOW:
        return "follow"
    if scene.outcome.kind != "none":
        return OUTCOME_LOOKS[scene.outcome.kind]
    if scene.content == "card" and scene.card and scene.card["kind"] == "confirm":
        return "confirm"
    return STATE_LOOKS[scene.state] if scene.state != MUTE else "muted"


def note_card(cv, scene: Scene, height: int):
    fs = fonts()
    x, y, w, _ = card_frame(cv, "NOTE", height)
    bottom = CARD["y"] + height - PAD
    lines = max(1, (bottom - (y + 6)) // line_step(fs["title"], 4))
    paragraph(cv, fs["title"], x, y + 6, scene.note, w, C["text"], lines, gap=4)


def approval_card(cv, scene: Scene, height: int):
    fs = fonts()
    x, y, w, fy = card_frame(cv, "APPROVE THIS?", height, accent=C["speak"])
    lines = max(1, (fy - 6 - (y + 2)) // line_step(fs["title"], 4))
    body = scene.note or "Waiting for your OK"
    paragraph(cv, fs["title"], x, y + 2, body, w, C["text"], lines, gap=4)
    footer = (
        "Say yes or hold the button"
        if scene.approval_voice
        else "Hold to approve, tap to decline"
    )
    cv.text(fs["small"], x, fy, footer, C["text3"])


def outcome_card(cv, scene: Scene, height: int):
    fs = fonts()
    outcome = scene.outcome
    label, title, detail, footer = OUTCOME_TEXT[outcome.kind]
    if outcome.kind != "interrupted":
        label = outcome.label.upper() or label
        title = outcome.title or title
        detail = outcome.detail or detail
        footer = outcome.footer or footer
    _, color, _, _ = look_of(OUTCOME_LOOKS[outcome.kind])
    x, y, w, fy = card_frame(cv, label, height, accent=color)
    yy = paragraph(cv, fs["title"], x, y + 2, title, w, C["text"], 2)
    chip = outcome.kind == "completed" and outcome.verified
    bottom = fy - (30 if chip else 6)
    lines = (bottom - (yy + 6)) // line_step(fs["body"], 3)
    if detail and lines > 0:
        paragraph(cv, fs["body"], x, yy + 6, detail, w, C["text2"], lines)
    if chip:
        text = "Verified"
        cw = fs["small"].width(text) + 26
        cv.rrect(x, fy - 26, cw, 20, 160, scale565(C["done"], 22))
        cv.icon(x + 6, fy - 23, icons()["check_14"], {0: C["done"]})
        cv.text(fs["small"], x + 21, fy - 23, text, C["done"])
    cv.text(fs["small"], x, fy, fit(fs["small"], footer, w), C["text3"])


def weather_colors(cut: int) -> dict[int, int]:
    colors = dict(WEATHER_COLORS)
    colors[assets.WEATHER_ROLES["cut"]] = cut
    return colors


def sky_index(sky: str) -> int:
    return assets.WEATHER.index(sky)


def degrees(value: int) -> str:
    return f"{value}{DEGREE}"


def answer_card(cv, data: dict, height: int):
    fs = fonts()
    x, y, w, fy = card_frame(
        cv, data.get("label", "").upper() or "QUICK ANSWER", height
    )
    value = data.get("value", "")
    if fs["big"].width(value) <= w:
        cv.text(fs["big"], x - 1, y + 6, value, C["text"])
    else:
        cv.text(fs["title"], x, y + 18, fit(fs["title"], value, w), C["text"])
    if data.get("sub"):
        cv.text(fs["body"], x, y + 60, fit(fs["body"], data["sub"], w), C["text2"])
    lines = min(2, (fy - (y + 92)) // line_step(fs["title"], 3))
    if data.get("title") and lines > 0:
        paragraph(cv, fs["title"], x, y + 92, data["title"], w, C["text"], lines)
    if data.get("source"):
        cv.text(fs["small"], x, fy, fit(fs["small"], data["source"], w), C["text3"])


def weather_card(cv, data: dict, height: int):
    fs = fonts()
    ic = icons()
    x, y, w, _ = card_frame(cv, data.get("place", "").upper(), height)
    colors = weather_colors(C["surface"])
    cv.icon(x - 2, y + 2, ic[f"weather_{data['sky']}_48"], colors)
    temp = degrees(data["temp"])
    high, low = f"H {degrees(data['high'])}", f"L {degrees(data['low'])}"
    side = max(fs["small"].width(high), fs["small"].width(low)) + 6
    if fs["big"].width(temp) <= w - 54 - side:
        cv.text(fs["big"], x + 54, y - 2, temp, C["text"])
    else:
        cv.text(
            fs["title"],
            x + 54,
            y + 12,
            fit(fs["title"], temp, w - 54 - side),
            C["text"],
        )
    cv.text(
        fs["body"],
        x + 54,
        y + 46,
        fit(fs["body"], data.get("text", ""), w - 54),
        C["text2"],
    )
    right(cv, fs["small"], x + w, y + 4, high, C["text2"])
    right(cv, fs["small"], x + w, y + 22, low, C["text3"])
    hours = data.get("hours", [])[:4]
    top = y + 76
    if hours and top + 70 <= CARD["y"] + height:
        col = w // 4
        cv.fill(x, top - 10, w, 1, C["surface_line"])
        for i, hour in enumerate(hours):
            cx = x + i * col + col // 2
            center(cv, fs["small"], cx, top, hour["at"], C["text3"])
            cv.icon(cx - 16, top + 16, ic[f"weather_{hour['sky']}_32"], colors)
            center(cv, fs["body"], cx, top + 54, degrees(hour["temp"]), C["text"])


def list_card(cv, data: dict, height: int):
    fs = fonts()
    x, y, w, _ = card_frame(cv, data.get("label", "").upper(), height)
    rows = (CARD["y"] + height - PAD - (y + 4) + 10) // LIST_STEP
    for i, item in enumerate(data.get("items", [])[: min(3, rows)]):
        color = C[TONES[item.get("tone", "info")]]
        ty = y + 4 + i * LIST_STEP
        cv.rrect(x, ty + 2, 3, 38, 24, color)
        if item.get("lead"):
            cv.text(fs["small"], x + 10, ty, item["lead"], color)
        cv.text(
            fs["body"],
            x + 10,
            ty + 15,
            fit(fs["body"], item.get("title", ""), w - 10),
            C["text"],
        )
        if item.get("sub"):
            cv.text(
                fs["small"],
                x + 10,
                ty + 33,
                fit(fs["small"], item["sub"], w - 10),
                C["text3"],
            )


def bar(cv, x, y, w, h, filled, color):
    cv.rrect(x, y, w, h, h * 8, C["track"])
    cv.rrect(x, y, max(h, filled), h, h * 8, color)


def timer_card(cv, timer: dict, height: int):
    fs = fonts()
    remaining, total = timer["remaining_s"], max(1, timer["total_s"])
    of = f"of {clock_text(total)}"
    label = timer.get("label", "").upper() or "TIMER"
    reserve = fs["small"].width(of) + 8
    x, y, w, fy = card_frame(cv, label, height, accent=C["speak"], reserve=reserve)
    value = clock_text(remaining)
    if fs["huge"].width(value) <= w + 2:
        cv.text(fs["huge"], x - 2, y + 6, value, C["text"])
    else:
        cv.text(fs["big"], x - 1, y + 14, value, C["text"])
    bar(
        cv, x, y + 86, w, 8, (w * (total - remaining) + total // 2) // total, C["speak"]
    )
    if timer.get("rings_at"):
        cv.text(fs["body"], x, y + 104, f"Rings at {timer['rings_at']}", C["text2"])
    right(cv, fs["small"], x + w, y - 20, of, C["text3"])
    if fy - (y + 104 + 20) >= 10:
        cv.text(fs["small"], x, fy, 'Say "stop the timer" to cancel', C["text3"])


def task_card(cv, data: dict, height: int):
    fs = fonts()
    ic = icons()
    x, y, w, fy = card_frame(cv, "IN THE BACKGROUND", height, accent=C["think"])
    ty = paragraph(cv, fs["title"], x, y + 2, data.get("title", ""), w, C["text"], 2)
    for i, step in enumerate(data.get("steps", [])[:3]):
        sy = ty + 6 + i * 24
        if sy + 20 > fy:
            break
        state = step.get("state", "todo")
        if state == "done":
            cv.icon(x, sy + 2, ic["check_14"], {0: C["done"]})
            color = C["text2"]
        elif state == "active":
            cv.rrect(x + 3, sy + 5, 8, 8, 64, C["think"])
            color = C["text"]
        else:
            cv.rrect(x + 3, sy + 5, 8, 8, 64, C["text3"])
            cv.rrect(x + 4, sy + 6, 6, 6, 48, C["surface"])
            color = C["text3"]
        cv.text(
            fs["body"], x + 22, sy, fit(fs["body"], step.get("text", ""), w - 22), color
        )
    if data.get("since"):
        cv.text(fs["small"], x, fy, f"Started at {data['since']}", C["text3"])


def confirm_card(cv, data: dict, height: int):
    fs = fonts()
    x, y, w, fy = card_frame(
        cv, data.get("action", "").upper(), height, accent=C["speak"]
    )
    cv.text(
        fs["title"],
        x,
        y + 2,
        fit(fs["title"], f"To {data.get('to', '')}", w),
        C["text"],
    )
    lift = 20 if height < CARD["h"] else 0
    bx, by, bw, bh = x, y + 32, w, 66 - lift
    cv.rrect(bx, by, bw, bh, 128, C["track"])
    paragraph(
        cv,
        fs["body"],
        bx + 10,
        by + 8,
        data.get("body", ""),
        bw - 20,
        C["text"],
        2 if lift else 3,
    )
    remaining = max(0, min(120, data["remaining_s"]))
    total = max(1, data.get("expires_in_s", 120))
    bar(cv, x, y + 110 - lift, w, 6, (w * remaining + total // 2) // total, C["speak"])
    cv.text(fs["body"], x, y + 124 - lift, 'Say "yes, send it"', C["text"])
    right(cv, fs["body"], x + w, y + 124 - lift, clock_text(remaining), C["speak"])
    if fy - (y + 124 - lift + 20) >= 0:
        cv.text(fs["small"], x, fy, "Press the button to cancel", C["text3"])


def glance_screen(cv, scene: Scene):
    fs = fonts()
    ic = icons()
    glance = scene.glance or {}
    x, y = GLANCE_X, CARD["y"]
    width = W - MARGIN - x
    clock, meridiem, date = clock_strings(scene.epoch)
    cv.text(fs["huge"], x - 2, y, clock, C["text"])
    cv.text(fs["body"], x + fs["huge"].width(clock) + 4, y + 36, meridiem, C["text2"])
    cv.text(fs["body"], x, y + 68, fit(fs["body"], date, width), C["text2"])
    weather = glance.get("weather")
    if weather:
        cv.fill(x, y + 96, width, 1, C["surface_line"])
        cv.icon(
            x - 2, y + 102, ic[f"weather_{weather['sky']}_32"], weather_colors(C["bg"])
        )
        temp = degrees(weather["temp"])
        cv.text(fs["title"], x + 36, y + 106, temp, C["text"])
        tx = x + 36 + fs["title"].width(temp) + 8
        cv.text(
            fs["body"],
            tx,
            y + 110,
            fit(fs["body"], weather.get("text", ""), W - MARGIN - tx),
            C["text2"],
        )
    upcoming = glance.get("next")
    if upcoming:
        cv.fill(x, y + 140, width, 1, C["surface_line"])
        cv.rrect(x + 1, y + 152, 4, 32, 32, C["think"])
        cv.text(
            fs["small"],
            x + 14,
            y + 148,
            fit(fs["small"], f"NEXT  {upcoming['at']}", width - 14),
            C["text3"],
        )
        cv.text(
            fs["body"],
            x + 14,
            y + 165,
            fit(fs["body"], upcoming["title"], width - 14),
            C["text"],
        )


def pairing_card(cv, scene: Scene, height: int):
    fs = fonts()
    x, y, w, fy = card_frame(cv, "BLUETOOTH PAIRING", height)
    code = f"{scene.pairing // 1000:03d} {scene.pairing % 1000:03d}"
    if fs["big"].width(code) > w:
        code = f"{scene.pairing:06d}"
    cv.text(fs["body"], x, y + 4, "Type this code in", C["text2"])
    cv.text(fs["big"], x - 1, y + 34, code, C["text"])
    cv.text(fs["body"], x, y + 94, "Slate Console.", C["text2"])
    if fy - (y + 94 + 20) >= 0:
        cv.icon(x, fy - 3, icons()["bluetooth"], {0: C["listen"]})
        cv.text(fs["small"], x + 18, fy, "Waiting for your laptop", C["text3"])


def offline_strip(cv, scene: Scene):
    y = H - STRIP_H
    cv.fill(0, y, W, STRIP_H, C["danger_bg"])
    cv.icon(
        MARGIN + 2,
        y + 7,
        icons()["wifi_14"],
        {0: C["text2"], 1: C["text2"], 2: C["text2"], 9: C["fail"]},
    )
    text = (
        "No Wi-Fi. Reconnecting"
        if scene.link == "no_wifi"
        else "Can't reach Slate. Retrying"
    )
    cv.text(fonts()["small"], MARGIN + 24, y + 6, text, C["text"])
    cv.mark("offline_strip", 0, y, W, STRIP_H)


def mic_ring(cv):
    cv.fill(0, 0, W, RING, C["listen"])
    cv.fill(0, H - RING, W, RING, C["listen"])
    cv.fill(0, RING, RING, H - 2 * RING, C["listen"])
    cv.fill(W - RING, RING, RING, H - 2 * RING, C["listen"])


def has_rail(scene: Scene) -> bool:
    return bool(scene.content) or scene.pairing is not None or scene.approval


def render(scene: Scene) -> Canvas:
    cv = Canvas()
    strip = scene.link != "online" and has_rail(scene)
    height = STRIP_CARD_H if strip else CARD["h"]
    glance = (
        not has_rail(scene)
        and scene.state == IDLE
        and scene.link == "online"
        and scene.glance is not None
        and scene.epoch is not None
    )
    if scene.pairing is not None:
        rail(cv, scene, "pairing")
        pairing_card(cv, scene, height)
    elif scene.approval:
        rail(cv, scene, "confirm")
        approval_card(cv, scene, height)
    elif scene.content:
        name = content_look(scene)
        ring = None
        word = None
        if scene.state == FOLLOW:
            ring = follow_ring(scene)
        elif scene.content == "card" and scene.card["kind"] == "timer":
            ring = progress_ring(
                scene.timer["remaining_s"], max(1, scene.timer["total_s"])
            )
        elif name == "think":
            ring = thinking_ring(scene.frame)
        rail(cv, scene, name, word=word, ring=ring)
        if scene.content == "note":
            note_card(cv, scene, height)
        elif scene.content == "outcome":
            outcome_card(cv, scene, height)
        else:
            kind = scene.card["kind"]
            if kind == "answer":
                answer_card(cv, scene.card, height)
            elif kind == "weather":
                weather_card(cv, scene.card, height)
            elif kind == "list":
                list_card(cv, scene.card, height)
            elif kind == "timer":
                timer_card(cv, scene.timer, height)
            elif kind == "task":
                task_card(cv, scene.card, height)
            elif kind == "confirm":
                confirm_card(cv, scene.card, height)
    elif glance:
        rail(cv, scene, "idle")
        glance_screen(cv, scene)
    else:
        stage_screen(cv, scene)
    status_bar(cv, scene, show_time=not glance)
    if strip:
        offline_strip(cv, scene)
    if scene.mic_live:
        mic_ring(cv)
    return cv
