import json
import os
import unittest
from contextlib import contextmanager
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from slate.app import app
from slate.screen.cards import verdict
from slate.voice.audio import SAMPLE_RATE

TOKEN = "device-token-for-tests"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def setUpModule():
    backends = patch("slate.voice.session.speech_backends", return_value={})
    backends.start()
    unittest.addModuleCleanup(backends.stop)


def scope_of(device_context: str) -> str:
    return device_context.split("opaque scope is ", 1)[1].split(".", 1)[0]


class Answers:
    def __init__(self, reply: str, tools: tuple[str, ...] = ()) -> None:
        self.reply = reply
        self.tools = tools
        self.pending = set()
        self.timings = {}
        self.last_run = {}
        self.contexts = []

    async def run(self, message, progress, *, device_context, place=None):
        self.contexts.append(device_context)
        for tool in self.tools:
            await progress({"type": "tool.started", "tool": tool})
            await progress({"type": "tool.completed", "tool": tool, "preview": "ok"})
        await progress({"type": "reply.delta", "delta": self.reply})
        return self.reply

    async def approve(self, run_id, request_id, choice):
        pass

    async def close(self):
        pass


class Schedules(Answers):
    def __init__(self, body: dict) -> None:
        super().__init__("Done.")
        self.body = body

    async def run(self, message, progress, *, device_context, place=None):
        await progress({"type": "tool.started", "tool": "mcp_slate_device_schedule"})
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://slate"
        ) as client:
            response = await client.post(
                "/api/schedules",
                json={"request": "Say it is time", "read_only": True, **self.body},
                headers={"Authorization": f"Bearer {scope_of(device_context)}"},
            )
            response.raise_for_status()
        return "OK."


class StartsResearch(Answers):
    def __init__(self) -> None:
        super().__init__("OK.")

    async def run(self, message, progress, *, device_context, place=None):
        await progress({"type": "tool.started", "tool": "start_background_task"})
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://slate"
        ) as client:
            response = await client.post(
                "/api/tasks",
                json={"title": "Headphones", "request": "Compare", "read_only": True},
                headers={"Authorization": f"Bearer {scope_of(device_context)}"},
            )
            response.raise_for_status()
        return "OK."


@contextmanager
def cloud(agent, said):
    async def transcribe(audio, *, timings):
        async for _ in audio:
            pass
        yield "What is seven plus five?"

    async def speak(text, *, timings):
        said.append(text)
        yield b"\x40\x10" * (SAMPLE_RATE // 50)

    with (
        patch.dict(
            os.environ,
            {"SLATE_DEVICE_TOKEN": TOKEN, "SLATE_TIME_ZONE": "America/Chicago"},
        ),
        patch("slate.voice.session.create_agent", return_value=agent),
        patch("slate.voice.session.transcribe_stream", transcribe),
        patch("slate.voice.session.speak_stream", speak),
        TestClient(app) as client,
    ):
        yield client


def receipt(command: dict) -> dict:
    return {
        "type": "receipt",
        "request_id": command["request_id"],
        "ok": True,
        "operation": command["operation"],
        "revision": 1,
        "state": 4,
        "color": "#4cc9f0",
        "radius": 24.0,
        "text": command["arguments"].get("text", ""),
        "custom": False,
    }


def turn(agent, hello: dict | None = None) -> tuple[str, list[dict], list[str]]:
    said: list[str] = []
    with cloud(agent, said) as client:
        with client.websocket_connect("/api/device/socket", headers=AUTH) as socket:
            socket.send_text(json.dumps(hello or {"type": "hello", "rate": 16000}))
            socket.send_text(json.dumps({"type": "start"}))
            while (started := json.loads(socket.receive_text()))["type"] != "turn":
                pass
            socket.send_bytes(b"\x10\x00" * 320)
            socket.send_text(json.dumps({"type": "end"}))
            events = []
            while True:
                message = socket.receive()
                if message.get("bytes") is not None:
                    continue
                event = json.loads(message["text"])
                events.append(event)
                if event["type"] == "command":
                    socket.send_text(json.dumps(receipt(event)))
                if event["type"] == "reply" and event.get("final"):
                    break
    return started["turn_id"], events, said


def of(events: list[dict], kind: str) -> list[dict]:
    return [event for event in events if event["type"] == kind]


class AgentScreenBlocks(unittest.TestCase):
    def test_a_value_block_becomes_a_card_and_is_never_said(self):
        agent = Answers("Seven plus five is twelve.\n---\nvalue: 12\nlabel: 7 + 5")
        turn_id, events, said = turn(agent)
        cards = of(events, "card")
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["turn_id"], turn_id)
        self.assertEqual(cards[0]["kind"], "answer")
        self.assertEqual(cards[0]["data"], {"value": "12", "label": "7 + 5"})
        self.assertEqual(verdict(cards[0]), "show")
        self.assertEqual(said, ["Seven plus five is twelve."])
        final = events[-1]
        self.assertEqual(final["text"], "Seven plus five is twelve.\n7 + 5: 12")
        self.assertNotIn("detail", final)
        self.assertLess(events.index(cards[0]), events.index(of(events, "outcome")[0]))

    def test_a_list_block_becomes_a_list_card(self):
        agent = Answers(
            "Jupiter, Saturn and Uranus.\n---\nlabel: Biggest planets\n"
            "- 1 | Jupiter | 139,820 km\n- 2 | Saturn | 116,460 km\n"
            "- 3 | Uranus | 50,724 km"
        )
        _, events, said = turn(agent)
        card = of(events, "card")[0]
        self.assertEqual(card["kind"], "list")
        self.assertEqual(len(card["data"]["items"]), 3)
        self.assertEqual(said, ["Jupiter, Saturn and Uranus."])

    def test_a_note_shows_at_once_on_a_board_and_rides_the_final_reply(self):
        agent = Answers("Got it.\n---\nnote: Saved: gate code 4512")
        hello = {"type": "hello", "rate": 16000, "mcu": "esp32s3"}
        turn_id, events, said = turn(agent, hello)
        commands = of(events, "command")
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0]["turn_id"], turn_id)
        self.assertEqual(commands[0]["operation"], "show_text")
        self.assertEqual(commands[0]["arguments"], {"text": "Saved: gate code 4512"})
        self.assertEqual(events[-1]["detail"], "Saved: gate code 4512")
        self.assertEqual(events[-1]["text"], "Got it.\nSaved: gate code 4512")
        self.assertEqual(said, ["Got it."])

    def test_a_browser_gets_the_note_only_on_the_final_reply(self):
        _, events, _ = turn(Answers("Got it.\n---\nnote: Saved: oat milk"))
        self.assertEqual(of(events, "command"), [])
        self.assertEqual(events[-1]["detail"], "Saved: oat milk")

    def test_no_block_leaves_the_screen_to_the_reply(self):
        _, events, said = turn(Answers("Hi! I'm doing well."))
        self.assertEqual(of(events, "card"), [])
        self.assertEqual(of(events, "command"), [])
        self.assertNotIn("detail", events[-1])
        self.assertEqual(events[-1]["text"], "Hi! I'm doing well.")
        self.assertEqual(said, ["Hi! I'm doing well."])

    def test_tool_frames_say_what_the_agent_is_doing(self):
        agent = Answers(
            "It is 391.", tools=("web_search", "mcp_slate_device_run_python", "memory")
        )
        _, events, _ = turn(agent)
        labels = [event.get("label") for event in of(events, "tool")]
        self.assertEqual(
            labels, ["Searching the web", "Working it out", "Using my memory"]
        )

    def test_the_turn_context_steers_answers_to_the_block_not_tools(self):
        agent = Answers("Twelve.")
        turn(agent)
        self.assertIn("screen block after ---", agent.contexts[0])
        self.assertIn("only when the user asks", agent.contexts[0])


class FailsToSchedule(Answers):
    def __init__(self) -> None:
        super().__init__(
            "Your reminder is set.\n---\nvalue: 5:00 PM\nlabel: Reminder set"
        )

    async def run(self, message, progress, *, device_context, place=None):
        await progress(
            {"type": "tool.started", "tool": "mcp_slate_device_schedule_task"}
        )
        await progress(
            {
                "type": "tool.completed",
                "tool": "mcp_slate_device_schedule_task",
                "preview": "error",
                "error": True,
            }
        )
        return self.reply


class UnverifiedWork(unittest.TestCase):
    def test_a_schedule_that_failed_shows_no_card_from_the_agent(self):
        _, events, said = turn(FailsToSchedule())
        self.assertEqual(of(events, "card"), [])
        self.assertEqual(of(events, "outcome")[0]["kind"], "unsuccessful")
        self.assertIn("couldn't save that task", said[0])


class ServerMadeCards(unittest.TestCase):
    def test_a_short_schedule_shows_a_timer(self):
        agent = Schedules({"title": "Ten minute timer", "in_seconds": 600})
        turn_id, events, _ = turn(agent)
        cards = of(events, "card")
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["turn_id"], turn_id)
        self.assertEqual(cards[0]["kind"], "timer")
        self.assertEqual(cards[0]["data"]["total_s"], 600)
        self.assertEqual(cards[0]["data"]["label"], "Ten minute timer")
        self.assertEqual(verdict(cards[0]), "show")

    def test_a_later_reminder_shows_its_time(self):
        agent = Schedules({"title": "Call Mom", "in_seconds": 5 * 3600})
        _, events, _ = turn(agent)
        card = of(events, "card")[0]
        self.assertEqual(card["kind"], "answer")
        self.assertEqual(card["data"]["label"], "Reminder set")
        self.assertEqual(card["data"]["title"], "Call Mom")

    def test_a_background_task_shows_a_task_card(self):
        _, events, said = turn(StartsResearch())
        card = of(events, "card")[0]
        self.assertEqual(card["kind"], "task")
        self.assertEqual(card["data"]["title"], "Headphones")
        self.assertEqual(card["ttl_s"], 1800)
        self.assertTrue(said[0].startswith("Started in the background"))


if __name__ == "__main__":
    unittest.main()
