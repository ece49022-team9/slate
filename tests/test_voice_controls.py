import json
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from hypothesis import given, settings
from hypothesis import strategies as st
from slate.voice.audio import SAMPLE_RATE
from slate.voice.controls import QUIETEST, control, number
from slate.voice.session import Hello, VoiceSession
from slate.voice.turn import Turn
from test_access import CHANGE, HELLO, link, service, signed_in


def setUpModule():
    backends = patch("slate.voice.session.speech_backends", return_value={})
    backends.start()
    unittest.addModuleCleanup(backends.stop)


class ControlTests(unittest.TestCase):
    def test_commands_and_what_they_set(self):
        for heard, volume, expected in (
            ("Turn it down.", 100, ("volume", 80, False)),
            (
                "Hey Slate, turn the volume down a bit please",
                100,
                ("volume", 90, False),
            ),
            ("turn it down a lot", 100, ("volume", 60, False)),
            ("Quieter.", 50, ("volume", 30, False)),
            ("A little quieter", 50, ("volume", 40, False)),
            ("You're too loud!", 60, ("volume", 40, False)),
            ("Louder", 60, ("volume", 80, False)),
            ("Can you turn it up?", 90, ("volume", 100, False)),
            ("speak up", 40, ("volume", 60, False)),
            ("Set the volume to 40 percent.", 100, ("volume", 40, False)),
            ("Set the volume to 40%.", 100, ("volume", 40, False)),
            ("volume 55", 100, ("volume", 55, False)),
            ("Set volume to forty five percent", 100, ("volume", 45, False)),
            ("Change the volume to seventy.", 100, ("volume", 70, False)),
            ("Volume to one hundred", 30, ("volume", 100, False)),
            ("Max volume", 30, ("volume", 100, False)),
            ("Half volume.", 30, ("volume", 50, False)),
            ("Set the volume to zero", 50, ("volume", QUIETEST, False)),
            ("Stop listening.", 100, ("mute", None, True)),
            ("Okay, mute yourself.", 100, ("mute", None, True)),
            ("Mute.", 100, ("mute", None, True)),
            ("Turn off your microphone", 100, ("mute", None, True)),
            ("Unmute", 100, ("unmute", None, False)),
        ):
            with self.subTest(heard=heard):
                found = control(heard, volume, False)
                self.assertIsNotNone(found)
                self.assertEqual((found.kind, found.volume, found.mute), expected)
                self.assertTrue(found.said)

    def test_ordinary_requests_go_to_the_agent(self):
        for heard in (
            "Turn down the heat",
            "Set a timer to 40 minutes",
            "What's the volume of a sphere?",
            "Mute the TV",
            "Stop",
            "Turn it off",
            "Turn the lights down",
            "Volume is too high on my laptop, how do I fix it?",
            "Set the volume to 140 percent",
            "Louder music please in the kitchen",
            "Tell Sam to stop listening to podcasts",
            "",
        ):
            with self.subTest(heard=heard):
                self.assertIsNone(control(heard, 100, False))

    def test_limits_are_said_out_loud(self):
        top = control("louder", 100, False)
        self.assertEqual((top.volume, top.said), (100, "I'm already at full volume."))
        bottom = control("quieter", QUIETEST, False)
        self.assertEqual(bottom.volume, QUIETEST)
        self.assertIn("as quiet as I go", bottom.said)

    def test_unmute_never_unmutes_remotely(self):
        for muted in (True, False):
            found = control("unmute yourself", 100, muted)
            self.assertEqual(found.fields(), {})
        self.assertIn("press it twice", control("unmute", 100, True).said)

    def test_spoken_numbers(self):
        for words, value in (
            ("40", 40),
            ("forty", 40),
            ("forty five", 45),
            ("forty five percent", 45),
            ("a hundred", 100),
            ("nineteen", 19),
            ("five", 5),
            ("loud", None),
            ("forty fifty", None),
            ("five forty", None),
        ):
            with self.subTest(words=words):
                self.assertEqual(number(words), value)

    @settings(max_examples=300, deadline=None)
    @given(
        st.integers(min_value=QUIETEST, max_value=100),
        st.sampled_from(
            ["louder", "quieter", "turn it up a bit", "turn it down a lot", "too loud"]
        ),
    )
    def test_relative_steps_move_the_right_way_and_stay_in_range(self, volume, said):
        found = control(said, volume, False)
        self.assertGreaterEqual(found.volume, QUIETEST)
        self.assertLessEqual(found.volume, 100)
        if "loud" in said and "too" not in said or "up" in said:
            self.assertGreaterEqual(found.volume, volume)
        else:
            self.assertLessEqual(found.volume, volume)

    @settings(max_examples=300, deadline=None)
    @given(st.integers(min_value=0, max_value=100))
    def test_any_absolute_volume_lands_in_range(self, value):
        found = control(f"set the volume to {value} percent", 100, False)
        self.assertEqual(found.volume, max(QUIETEST, value))

    @settings(max_examples=300, deadline=None)
    @given(st.text(max_size=60))
    def test_never_mutes_or_changes_volume_unasked(self, heard):
        found = control(heard, 100, False)
        if found is not None:
            words = heard.lower()
            self.assertTrue(
                any(
                    cue in words
                    for cue in (
                        "mute",
                        "listen",
                        "mic",
                        "volume",
                        "loud",
                        "quiet",
                        "soft",
                        "up",
                        "down",
                        "hear",
                    )
                ),
                heard,
            )


class Agent:
    def __init__(self):
        self.messages = []
        self.timings = {}
        self.last_run = {}
        self.run_id = None

    async def run(self, message, progress, *, device_context=None, place=None):
        self.messages.append(message)
        await progress({"type": "reply.delta", "delta": "Agent reply here."})
        return "Agent reply here."

    async def close(self):
        pass


class SessionControlTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.agent = Agent()
        socket = Mock(send_text=AsyncMock(), send_bytes=AsyncMock(), close=AsyncMock())
        with patch("slate.voice.session.create_agent", return_value=self.agent):
            self.session = VoiceSession(socket, Hello(type="hello", rate=SAMPLE_RATE))
        self.spoken = []

    async def asyncTearDown(self):
        await self.session.close()

    async def speak(self, text, *, timings):
        self.spoken.append(text)
        yield b"\x01\x00" * 160

    def frames(self):
        return [
            json.loads(call.args[0])
            for call in self.session.socket.send_text.await_args_list
        ]

    async def say(self, heard, turn_id="c1"):
        async def transcribe(audio, *, timings, pauses=False, flush_seconds=None):
            yield heard

        self.session.turn = Turn(id=turn_id)
        with (
            patch("slate.voice.session.transcribe_stream", transcribe),
            patch("slate.voice.session.speak_stream", self.speak),
        ):
            await self.session.transcribe(self.session.turn)
        return self.frames()[-1]

    async def rest(self, muted=False):
        await self.session.control(
            {"type": "device_state", "resting": True, "muted": muted}
        )

    async def test_volume_commands_answer_without_the_agent(self):
        await self.rest()
        final = await self.say("Turn it down.", "c1")
        self.assertEqual(final["volume"], 80)
        self.assertEqual(final["text"], "Turned it down to 80 percent.")
        self.assertEqual(self.spoken, ["Turned it down to 80 percent."])
        self.assertNotIn("mute", final)
        final = await self.say("Set the volume to 40 percent.", "c2")
        self.assertEqual(final["volume"], 40)
        final = await self.say("louder", "c3")
        self.assertEqual(final["volume"], 60)
        self.assertEqual(self.session.volume, 60)
        self.assertEqual(self.agent.messages, [])
        kinds = [f["kind"] for f in self.frames() if f["type"] == "outcome"]
        self.assertEqual(kinds, ["completed"] * 3)
        self.assertEqual(self.session.reports["c3"]["control"], "volume")

    async def test_stop_listening_mutes_after_the_reply(self):
        await self.rest()
        final = await self.say("Stop listening.")
        self.assertEqual(final["mute"], True)
        self.assertNotIn("volume", final)
        self.assertIn("Press the button twice", final["text"])
        self.assertEqual(self.agent.messages, [])

    async def test_unmute_by_voice_only_explains_the_button(self):
        await self.rest(muted=True)
        final = await self.say("Unmute yourself")
        self.assertNotIn("mute", final)
        self.assertNotIn("volume", final)
        self.assertIn("press it twice", final["text"])
        self.assertFalse(any(f["type"] == "settings" for f in self.frames()))

    async def test_other_requests_still_reach_the_agent(self):
        await self.rest()
        final = await self.say("Turn down the heat")
        self.assertEqual(self.agent.messages, ["Turn down the heat"])
        self.assertNotIn("volume", final)

    async def test_firmware_without_device_state_keeps_the_agent_path(self):
        final = await self.say("Turn it down.")
        self.assertEqual(self.agent.messages, ["Turn it down."])
        self.assertNotIn("volume", final)
        self.assertNotIn("mute", final)

    async def test_settings_frame_tracks_the_volume(self):
        await self.rest()
        frame = await self.session.settings(30, True)
        self.assertEqual(frame, {"type": "settings", "volume": 30, "mute": True})
        self.assertEqual(self.frames()[-1], frame)
        self.assertEqual(self.session.volume, 30)
        final = await self.say("louder")
        self.assertEqual(final["volume"], 50)


class SettingsRouteTests(unittest.TestCase):
    def test_the_web_app_sets_volume_and_mute_on_the_connected_slate(self):
        with service() as client:
            signed_in(client)
            token, device = link(client)
            path = f"/api/devices/{device['id']}/settings"
            self.assertEqual(
                client.get(path).json(), {"online": False, "supported": False}
            )
            self.assertEqual(
                client.post(path, json={"volume": 40}, headers=CHANGE).status_code, 409
            )
            with client.websocket_connect(
                "/api/device/socket", headers={"Authorization": f"Bearer {token}"}
            ) as socket:
                socket.send_text(HELLO)
                old = client.post(path, json={"volume": 40}, headers=CHANGE)
                self.assertEqual(old.status_code, 409)
                self.assertIn("firmware", old.json()["detail"])
                state = {"type": "device_state", "resting": True, "muted": False}
                socket.send_text(json.dumps(state))
                self.assertEqual(json.loads(socket.receive_text())["type"], "tasks")
                for _ in range(100):
                    if client.get(path).json()["supported"]:
                        break
                    time.sleep(0.01)
                self.assertEqual(
                    client.get(path).json(),
                    {"online": True, "supported": True, "volume": 100, "muted": False},
                )
                changed = client.post(path, json={"volume": 40}, headers=CHANGE)
                self.assertEqual(changed.status_code, 200, changed.text)
                self.assertEqual(changed.json()["volume"], 40)
                self.assertEqual(
                    json.loads(socket.receive_text()),
                    {"type": "settings", "volume": 40},
                )
                muted = client.post(path, json={"mute": True}, headers=CHANGE)
                self.assertTrue(muted.json()["muted"])
                self.assertEqual(
                    json.loads(socket.receive_text()),
                    {"type": "settings", "mute": True},
                )
                socket.send_text(json.dumps({**state, "muted": True}))
                for _ in range(100):
                    if client.get(path).json()["muted"]:
                        break
                    time.sleep(0.01)
                self.assertTrue(client.get(path).json()["muted"])

    def test_bad_settings_and_strangers_are_refused(self):
        with service() as client:
            signed_in(client)
            token, device = link(client)
            path = f"/api/devices/{device['id']}/settings"
            for body in (
                {},
                {"mute": False},
                {"volume": 101},
                {"volume": -1},
                {"volume": 5},
                {"volume": "loud"},
                {"volume": 50, "extra": 1},
            ):
                with self.subTest(body=body):
                    response = client.post(path, json=body, headers=CHANGE)
                    self.assertEqual(response.status_code, 422)
            self.assertEqual(
                client.post(
                    "/api/devices/nope/settings", json={"volume": 50}, headers=CHANGE
                ).status_code,
                404,
            )
            self.assertEqual(client.post(path, json={"volume": 50}).status_code, 403)
            client.cookies.clear()
            self.assertEqual(
                client.post(path, json={"volume": 50}, headers=CHANGE).status_code, 401
            )
            self.assertEqual(
                client.post(
                    path,
                    json={"volume": 50},
                    headers={**CHANGE, "Authorization": f"Bearer {token}"},
                ).status_code,
                401,
            )


if __name__ == "__main__":
    unittest.main()
