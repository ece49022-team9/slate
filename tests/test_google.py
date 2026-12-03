import asyncio
import base64
import email
import unittest
from datetime import date, datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from hypothesis import given, settings
from hypothesis import strategies as st
from slate.agent import google_mcp, runtime
from slate.agent.guard import decide
from slate.tasks.speech import question_for
from slate.voice.session import reads_only, tool_fields

ZONE = ZoneInfo("America/Indiana/Indianapolis")
NOW = datetime(2026, 12, 3, 10, 7, tzinfo=ZONE)
PREFIXES = ("mcp_slate_google_", "mcp__slate_google__")
READ_NAMES = (
    "calendar_events",
    "calendar_free_times",
    "gmail_search",
    "gmail_read",
    "gmail_find_address",
)
WRITE_NAMES = (
    "gmail_send",
    "calendar_add_event",
    "calendar_change_event",
    "calendar_delete_event",
)


def nowhere(_ref):
    raise AssertionError("Google tools never look at the browser")


def at(hour: int, minute: int = 0, day: int = 4) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=ZONE)


class FreeSlotTest(unittest.TestCase):
    def test_afternoon_around_meetings(self):
        busy = [(at(13), at(14)), (at(13, 30), at(14, 30)), (at(16), at(16, 15))]
        slots = google_mcp.free_slots(at(12), at(17), busy, timedelta(minutes=30))
        self.assertEqual(
            slots, [(at(12), at(13)), (at(14, 30), at(16)), (at(16, 15), at(17))]
        )

    def test_short_gaps_are_dropped_and_edges_clip(self):
        busy = [(at(11), at(12, 20)), (at(12, 40), at(18))]
        slots = google_mcp.free_slots(at(12), at(17), busy, timedelta(minutes=30))
        self.assertEqual(slots, [])

    def test_no_events_means_the_whole_window(self):
        slots = google_mcp.free_slots(at(12), at(17), [], timedelta(minutes=30))
        self.assertEqual(slots, [(at(12), at(17))])

    @settings(max_examples=200, deadline=None)
    @given(
        st.lists(st.tuples(st.integers(0, 24 * 4), st.integers(1, 16)), max_size=12),
        st.integers(1, 90),
    )
    def test_slots_never_overlap_busy_time(self, raw, minimum):
        start = at(0, 0)
        busy = [
            (start + timedelta(minutes=15 * a), start + timedelta(minutes=15 * (a + b)))
            for a, b in raw
        ]
        begin, finish = at(8), at(21)
        slots = google_mcp.free_slots(begin, finish, busy, timedelta(minutes=minimum))
        for slot_from, slot_to in slots:
            self.assertLessEqual(begin, slot_from)
            self.assertLessEqual(slot_to, finish)
            self.assertGreaterEqual(slot_to - slot_from, timedelta(minutes=minimum))
            for taken_from, taken_to in busy:
                self.assertFalse(slot_from < taken_to and taken_from < slot_to)
        for earlier, later in zip(slots, slots[1:], strict=False):
            self.assertLess(earlier[1], later[0])


class WindowTest(unittest.TestCase):
    def test_days(self):
        self.assertEqual(google_mcp.resolve_day("today", NOW), date(2026, 12, 3))
        self.assertEqual(google_mcp.resolve_day("Tomorrow", NOW), date(2026, 12, 4))
        self.assertEqual(google_mcp.resolve_day("friday", NOW), date(2026, 12, 4))
        self.assertEqual(google_mcp.resolve_day("thursday", NOW), date(2026, 12, 3))
        self.assertEqual(google_mcp.resolve_day("next monday", NOW), date(2026, 12, 7))
        self.assertEqual(google_mcp.resolve_day("2026-12-25", NOW), date(2026, 12, 25))
        with self.assertRaises(google_mcp.GoogleError):
            google_mcp.resolve_day("someday", NOW)

    def test_parts_and_clock(self):
        begin, finish = google_mcp.window("tomorrow", "afternoon", "", "", NOW)
        self.assertEqual((begin, finish), (at(12), at(17)))
        begin, finish = google_mcp.window("friday", "", "2pm", "15:00", NOW)
        self.assertEqual((begin, finish), (at(14), at(15)))
        self.assertEqual(google_mcp.resolve_clock("12am").hour, 0)
        self.assertEqual(google_mcp.resolve_clock("12:30 pm").hour, 12)
        with self.assertRaises(google_mcp.GoogleError):
            google_mcp.window("today", "", "15:00", "14:00", NOW)

    def test_spoken(self):
        self.assertEqual(google_mcp.spoken_span(at(13), at(14, 30)), "1 PM to 2:30 PM")
        self.assertEqual(google_mcp.spoken_time(at(0, 5)), "12:05 AM")
        self.assertEqual(
            google_mcp.spoken_day(date(2026, 12, 4), NOW.date()), "tomorrow"
        )
        self.assertEqual(
            google_mcp.spoken_day(date(2026, 12, 7), NOW.date()), "Monday, December 7"
        )


class FakeGoogle(google_mcp.Google):
    def __init__(self, events):
        super().__init__(None, None)
        self.listed = events
        self.calls = []

    async def events(self, begin, finish):
        return [
            event
            for event in self.listed
            if event["start"] < finish and event["end"] > begin
        ]

    async def own_address(self):
        return "me@example.com"

    async def call(self, method, url, *, params=None, json=None):
        self.calls.append((method, url, params, json))
        return {"id": "sent-1", "threadId": "thread-1"}


def event(title, starts, ends, busy=True):
    return {
        "id": title,
        "calendar_id": "primary",
        "calendar": "Me",
        "title": title,
        "start": starts,
        "end": ends,
        "all_day": False,
        "busy": busy,
        "location": "",
        "attendees": [],
    }


def run_tool(server, name, **args):
    return asyncio.run(server.call_tool(name, args)).structured_content


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.clock = mock.patch.object(
            google_mcp, "datetime", wraps=datetime, now=lambda zone=None: NOW
        )

    def test_free_times_tomorrow_afternoon(self):
        fake = FakeGoogle(
            [
                event("Lab", at(13), at(14, 15)),
                event("Focus", at(15), at(16), busy=False),
                event("Call", at(16, 30), at(17, 30)),
            ]
        )
        server = google_mcp.build_server(fake)
        with mock.patch.object(google_mcp, "home_zone", return_value=ZONE):
            with self.clock:
                found = run_tool(
                    server, "calendar_free_times", day="tomorrow", part="afternoon"
                )
        self.assertEqual(found["free"], ["12 PM to 1 PM", "2:15 PM to 4:30 PM"])
        self.assertEqual(found["day"], "tomorrow")
        self.assertFalse(found["fully_free"])

    def test_today_starts_from_now(self):
        fake = FakeGoogle([])
        server = google_mcp.build_server(fake)
        with mock.patch.object(google_mcp, "home_zone", return_value=ZONE):
            with self.clock:
                found = run_tool(
                    server, "calendar_free_times", day="today", part="morning"
                )
        self.assertEqual(found["free"], ["10:15 AM to 12 PM"])

    def test_send_builds_a_real_message(self):
        fake = FakeGoogle([])
        server = google_mcp.build_server(fake)
        found = run_tool(
            server,
            "gmail_send",
            to=["Prajeeth <prajeeth@example.com>"],
            subject="Free times tomorrow",
            body="I'm free 12 to 1 and 2:15 to 4:30 tomorrow.",
            summary="free 12 to 1 and 2:15 to 4:30",
            to_name="Prajeeth",
        )
        self.assertTrue(found["sent"])
        method, url, _, payload = fake.calls[-1]
        self.assertEqual((method, url), ("POST", f"{google_mcp.GMAIL}/messages/send"))
        sent = email.message_from_bytes(base64.urlsafe_b64decode(payload["raw"]))
        self.assertEqual(sent["To"], "prajeeth@example.com")
        self.assertEqual(sent["From"], "me@example.com")
        self.assertEqual(sent["Subject"], "Free times tomorrow")

    def test_not_signed_in_says_so(self):
        server = google_mcp.build_server(google_mcp.Google(None, None))
        found = run_tool(server, "gmail_search", query="from:someone")
        self.assertIn("Google sign in", found["error"])

    def test_placeholder_env_is_not_a_login(self):
        with mock.patch.dict(
            "os.environ",
            {
                "SLATE_GOOGLE_CLIENT_ID": "id",
                "SLATE_GOOGLE_CLIENT_SECRET": "secret",
                "SLATE_GOOGLE_REFRESH_TOKEN": "${SLATE_GOOGLE_REFRESH_TOKEN}",
            },
        ):
            self.assertIsNone(google_mcp.Credentials.from_env())

    def test_html_mail_becomes_text(self):
        html = base64.urlsafe_b64encode(
            b"<p>Hi<br>Demo moved to <b>4</b></p><script>x()</script>"
        ).decode()
        text = google_mcp.plain_text({"mimeType": "text/html", "body": {"data": html}})
        self.assertEqual(text, "Hi\nDemo moved to 4")


class GuardTest(unittest.TestCase):
    def test_reads_never_ask(self):
        for prefix in PREFIXES:
            for name in READ_NAMES:
                self.assertIsNone(decide(prefix + name, {}, nowhere).ask, name)

    def test_writes_always_ask(self):
        for prefix in PREFIXES:
            for name in WRITE_NAMES:
                self.assertIsNotNone(decide(prefix + name, {}, nowhere).ask, name)

    def test_unknown_google_tool_asks(self):
        found = decide("mcp_slate_google_gmail_trash", {"id": "x"}, nowhere)
        self.assertEqual(found.ask, "Run gmail trash")

    def test_send_names_recipient_subject_and_summary(self):
        found = decide(
            "mcp_slate_google_gmail_send",
            {
                "to": ["prajeeth@example.com"],
                "to_name": "Prajeeth",
                "subject": "Free times tomorrow",
                "summary": "You're free 12 to 1 and after 2:15.",
                "body": "long body",
            },
            nowhere,
        )
        self.assertEqual(
            found.ask,
            "Send email to Prajeeth at prajeeth@example.com: Free times tomorrow. "
            "It says You're free 12 to 1 and after 2:15",
        )
        self.assertEqual(
            question_for(found.ask),
            "Slate wants to email Prajeeth at prajeeth@example.com, subject Free "
            "times tomorrow, saying you're free 12 to 1 and after 2:15. This sends "
            "it as you. Yes or no?",
        )

    def test_send_to_several_lists_every_address(self):
        found = decide(
            "mcp_slate_google_gmail_send",
            {
                "to": "a@example.com, b@example.com",
                "cc": ["c@example.com"],
                "subject": "Hi",
            },
            nowhere,
        )
        self.assertEqual(
            found.ask,
            "Send email to a@example.com, b@example.com, copying c@example.com: Hi",
        )

    def test_spending_words_in_a_summary_do_not_say_money(self):
        found = decide(
            "mcp_slate_google_gmail_send",
            {
                "to": ["a@example.com"],
                "subject": "Order",
                "summary": "pay the bill and book it",
            },
            nowhere,
        )
        self.assertIn("This sends it as you.", question_for(found.ask))
        self.assertNotIn("money", question_for(found.ask))

    def test_calendar_labels(self):
        added = decide(
            "mcp_slate_google_calendar_add_event",
            {"title": "Meeting with Shreya", "day": "2026-12-04", "start": "15:00"},
            nowhere,
        )
        self.assertEqual(
            added.ask,
            "Add calendar event Meeting with Shreya on Friday, December 4 at 3 PM",
        )
        self.assertIn("This changes your calendar.", question_for(added.ask))
        invited = decide(
            "mcp_slate_google_calendar_add_event",
            {
                "title": "Sync",
                "day": "tomorrow",
                "start": "9:30am",
                "attendees": ["x@example.com"],
            },
            nowhere,
        )
        self.assertEqual(
            invited.ask,
            "Add calendar event Sync tomorrow at 9:30 AM, inviting x@example.com",
        )
        self.assertIn("Google emails the invitation", question_for(invited.ask))
        moved = decide(
            "mcp_slate_google_calendar_change_event",
            {"event_id": "e", "title": "Gym", "day": "friday", "start": "7am"},
            nowhere,
        )
        self.assertEqual(
            moved.ask, "Change calendar event Gym: move it to friday at 7 AM"
        )
        gone = decide(
            "mcp_slate_google_calendar_delete_event",
            {"event_id": "e", "title": "Gym"},
            nowhere,
        )
        self.assertEqual(gone.ask, "Delete calendar event Gym")

    @settings(max_examples=200, deadline=None)
    @given(st.dictionaries(st.text(max_size=12), st.text(max_size=40), max_size=6))
    def test_send_asks_whatever_the_arguments(self, args):
        for prefix in PREFIXES:
            self.assertIsNotNone(decide(prefix + "gmail_send", args, nowhere).ask)
            self.assertIsNotNone(
                decide(prefix + "calendar_add_event", args, nowhere).ask
            )


class SessionTest(unittest.TestCase):
    def test_labels(self):
        expected = {
            "calendar_events": "Checking your calendar",
            "calendar_free_times": "Checking your calendar",
            "calendar_add_event": "Adding to your calendar",
            "gmail_search": "Checking your email",
            "gmail_read": "Reading your email",
            "gmail_send": "Sending email",
        }
        for name, label in expected.items():
            for prefix in PREFIXES:
                self.assertEqual(tool_fields(prefix + name), {"label": label})

    def test_reads_do_not_hold_speech(self):
        for name in READ_NAMES:
            self.assertTrue(reads_only("mcp_slate_google_" + name), name)
        for name in WRITE_NAMES:
            self.assertFalse(reads_only("mcp_slate_google_" + name), name)


class RuntimeTest(unittest.TestCase):
    def test_server_config_keeps_tokens_out_of_the_profile(self):
        config = {}
        with mock.patch.dict(
            "os.environ",
            {"SLATE_GOOGLE_REFRESH_TOKEN": "real-token", "SLATE_TIME_ZONE": "UTC"},
        ):
            runtime.configure_tools(config)
        google = config["mcp_servers"]["slate-google"]
        self.assertEqual(google["args"], ["-m", "slate.agent.google_mcp"])
        self.assertEqual(
            google["env"]["SLATE_GOOGLE_REFRESH_TOKEN"], "${SLATE_GOOGLE_REFRESH_TOKEN}"
        )
        self.assertEqual(google["env"]["SLATE_TIME_ZONE"], "UTC")
        self.assertNotIn("real-token", str(config))
        self.assertIn("mcp-slate-google", config["platform_toolsets"]["api_server"])


if __name__ == "__main__":
    unittest.main()
