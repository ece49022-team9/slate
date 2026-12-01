import json
import unittest

from slate.voice.device import ProtocolDevice


class Socket:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, text: str) -> None:
        self.sent.append(json.loads(text))


def command(turn_id: str) -> dict:
    return {
        "type": "command",
        "request_id": "a" * 32,
        "turn_id": turn_id,
        "operation": "set_orb",
        "arguments": {"color": "#0000FF", "radius": 30},
    }


class ProtocolDeviceTests(unittest.IsolatedAsyncioTestCase):
    async def test_answers_a_command_for_its_active_turn(self):
        device = ProtocolDevice("http://slate.invalid", "token")
        device.socket = Socket()
        device.active = "turn-1"
        await device.on_event(command("turn-1"))
        receipt = device.socket.sent[-1]
        self.assertEqual(receipt["type"], "receipt")
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["color"], "#0000ff")

    async def test_refuses_a_command_for_another_turn(self):
        device = ProtocolDevice("http://slate.invalid", "token")
        device.socket = Socket()
        device.active = "turn-2"
        await device.on_event(command("turn-1"))
        receipt = device.socket.sent[-1]
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["error"]["code"], "turn_expired")

    async def test_refuses_a_command_while_idle(self):
        device = ProtocolDevice("http://slate.invalid", "token")
        device.socket = Socket()
        await device.on_event(command("turn-1"))
        self.assertEqual(device.socket.sent[-1]["error"]["code"], "turn_expired")


if __name__ == "__main__":
    unittest.main()
