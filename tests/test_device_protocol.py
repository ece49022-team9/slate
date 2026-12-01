import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import urllib.request
from pathlib import Path

from fastapi import HTTPException
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError
from slate.device import (
    REQUEST_ID,
    ApprovalCleared,
    Approve,
    DeviceRejected,
    DeviceRejection,
    DeviceSDK,
    DeviceStatus,
    OrbRequest,
    Outcome,
    Played,
    TextRequest,
    command_error,
    outcome_message,
    receipt,
    rejection,
    screen_detail,
)

ROOT = Path(__file__).resolve().parents[1]
VECTORS = json.loads((ROOT / "tests/vectors/device_protocol.json").read_text())
ARDUINOJSON = "ArduinoJson-v7.4.2.h"
ARDUINOJSON_URL = (
    "https://github.com/bblanchon/ArduinoJson/releases/download/v7.4.2/" + ARDUINOJSON
)
ARDUINOJSON_SHA256 = "a05ac98f4481d2398c103ca5ffcce8e2fcd7fa2fa1d8d9f38d5757454f448d97"
TURN = "0123456789abcdef"
REQUEST = "0123456789abcdef0123456789abcdef"


def arduinojson() -> bytes:
    cache = (
        Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
        / "slate"
        / ARDUINOJSON
    )
    if not cache.exists():
        cache.parent.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(ARDUINOJSON_URL, timeout=60) as response:
            data = response.read()
        partial = cache.with_suffix(".partial")
        partial.write_bytes(data)
        partial.replace(cache)
    data = cache.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if digest != ARDUINOJSON_SHA256:
        raise RuntimeError(
            f"slate.test: {cache} has sha256 {digest}, expected "
            f"{ARDUINOJSON_SHA256}; delete it and rerun"
        )
    return data


class Firmware:
    def __init__(self) -> None:
        self.directory = tempfile.TemporaryDirectory(prefix="slate-device-host-")
        work = Path(self.directory.name)
        (work / "ArduinoJson.h").write_bytes(arduinojson())
        compiler = (
            os.environ.get("CXX") or shutil.which("clang++") or shutil.which("g++")
        )
        if compiler is None:
            raise RuntimeError("slate.test: no C++ compiler; install clang++ or g++")
        binary = work / "device_command"
        subprocess.run(
            [
                compiler,
                "-std=c++17",
                "-O1",
                "-Wall",
                "-Wno-unused-function",
                f"-I{ROOT / 'tests/firmware_host'}",
                f"-I{work}",
                f"-I{ROOT / 'firmware/main'}",
                str(ROOT / "tests/firmware_host/harness.cpp"),
                str(ROOT / "firmware/main/device_command.cpp"),
                "-o",
                str(binary),
            ],
            check=True,
        )
        self.process = subprocess.Popen(
            [str(binary)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )

    def ask(self, request: dict) -> dict:
        assert self.process.stdin is not None and self.process.stdout is not None
        self.process.stdin.write(json.dumps(request) + "\n")
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        if not line:
            raise RuntimeError("slate.test: the firmware host build exited")
        answer = json.loads(line)
        if "harness_error" in answer:
            raise RuntimeError(f"slate.test: harness error {answer['harness_error']}")
        return answer

    def cloud(self, raw: str, active_turn: str) -> dict:
        return self.ask({"kind": "cloud", "raw": raw, "active_turn": active_turn})

    def close(self) -> None:
        if self.process.stdin is not None:
            self.process.stdin.close()
        self.process.wait(timeout=10)
        self.directory.cleanup()


firmware: Firmware | None = None


def setUpModule() -> None:
    global firmware
    firmware = Firmware()


def tearDownModule() -> None:
    if firmware is not None:
        firmware.close()


def raw_message(vector: dict) -> str:
    return vector["raw"] if "raw" in vector else json.dumps(vector["message"])


def printable_text() -> st.SearchStrategy:
    return st.text(alphabet=st.characters(min_codepoint=32, max_codepoint=126))


def messages() -> st.SearchStrategy:
    colors = st.one_of(
        st.from_regex(r"#[0-9a-fA-F]{6}", fullmatch=True),
        st.from_regex(r"#[0-9a-f]{6}\x00[a-z]?", fullmatch=True),
        st.text(max_size=9),
        st.integers(),
        st.none(),
    )
    radii = st.one_of(
        st.floats(min_value=0, max_value=60, allow_nan=False),
        st.floats(min_value=9.999999, max_value=10.000001),
        st.floats(min_value=44.999999, max_value=45.000001),
        st.integers(min_value=-10, max_value=10**20),
        st.booleans(),
        st.text(max_size=4),
        st.none(),
    )
    texts = st.one_of(
        printable_text().filter(lambda text: len(text) <= 70),
        st.text(max_size=70),
        st.integers(),
    )
    orb = st.fixed_dictionaries({"color": colors, "radius": radii})
    words = st.fixed_dictionaries({"text": texts})
    extra = st.dictionaries(
        st.sampled_from(["glow", "size", "x"]), st.integers(), max_size=1
    )
    arguments = st.one_of(
        orb,
        words,
        st.builds(lambda base, more: {**base, **more}, st.one_of(orb, words), extra),
        st.just({}),
        st.lists(st.integers(), max_size=2),
        st.none(),
    )
    return st.fixed_dictionaries(
        {
            "type": st.just("command"),
            "request_id": st.one_of(
                st.just(REQUEST),
                st.just(REQUEST + "\x00"),
                st.from_regex(r"[0-9a-f]{32}", fullmatch=True),
                st.text(max_size=33),
                st.none(),
            ),
            "turn_id": st.one_of(
                st.just(TURN),
                st.just(TURN + "\x00x"),
                st.just("fedcba9876543210"),
                st.text(max_size=17),
                st.none(),
                st.integers(),
            ),
            "operation": st.one_of(
                st.sampled_from(
                    [
                        "set_orb",
                        "show_text",
                        "get_status",
                        "reset_orb",
                        "SET_ORB",
                        "get_status\x00x",
                    ]
                ),
                st.text(max_size=10),
                st.none(),
            ),
            "arguments": arguments,
        }
    )


class SharedVectorTests(unittest.TestCase):
    def test_python_boundary_matches_every_command_vector(self):
        for vector in VECTORS["commands"]:
            with self.subTest(vector["name"]):
                message = json.loads(raw_message(vector))
                self.assertEqual(
                    command_error(message, vector["active_turn"]), vector["expect"]
                )

    def test_firmware_matches_every_command_vector(self):
        assert firmware is not None
        for vector in VECTORS["commands"]:
            with self.subTest(vector["name"]):
                raw = raw_message(vector)
                answer = firmware.cloud(raw, vector["active_turn"])
                sent = json.loads(raw)
                echo = sent.get("request_id")
                echo = (
                    echo if isinstance(echo, str) and REQUEST_ID.fullmatch(echo) else ""
                )
                got = answer["receipt"]
                self.assertEqual(answer["code"] or None, vector["expect"])
                if vector["expect"] is None:
                    status = DeviceStatus.model_validate(
                        {key: value for key, value in got.items() if key != "type"}
                    )
                    self.assertEqual(got["type"], "receipt")
                    self.assertEqual(status.request_id, echo)
                    self.assertEqual(status.operation, sent["operation"])
                    shown = vector["display"]
                    self.assertEqual(status.color, shown["color"])
                    self.assertEqual(status.radius, shown["radius"])
                    self.assertEqual(status.text, shown["text"])
                    self.assertNotIn("slate.device.rejected", answer["printed"])
                else:
                    self.assertEqual(got, rejection(echo, vector["expect"]))
                    DeviceRejection.model_validate(
                        {key: value for key, value in got.items() if key != "type"}
                    )
                    self.assertFalse(answer["display"]["changed"])
                    self.assertIn(
                        f"slate.device.rejected: {echo} {vector['expect']}",
                        answer["printed"],
                    )

    def test_firmware_serial_commands_use_the_same_codes(self):
        assert firmware is not None
        for vector in VECTORS["serial"]:
            with self.subTest(vector["name"]):
                answer = firmware.ask({"kind": "serial", "line": vector["line"]})
                printed = answer["printed"]
                if vector["expect"] == "no_receipt":
                    self.assertEqual(
                        printed, "slate.device.error: invalid request id\n"
                    )
                    continue
                line = next(
                    entry
                    for entry in printed.splitlines()
                    if entry.startswith("slate.device:")
                )
                head, _, payload = line.partition(" ")
                self.assertEqual(head, f"slate.device:{REQUEST}")
                got = json.loads(payload)
                if vector["expect"] is None:
                    self.assertIs(got["ok"], True)
                    shown = vector.get("display")
                    if shown:
                        text = bytes.fromhex(got["text_hex"]).decode("ascii")
                        self.assertEqual(
                            (got["color"], got["radius"], text),
                            (shown["color"], shown["radius"], shown["text"]),
                        )
                    if vector.get("health"):
                        self.assertEqual(got["network"], True)
                else:
                    self.assertEqual(
                        got,
                        {
                            "request_id": REQUEST,
                            "ok": False,
                            "error": {"code": vector["expect"]},
                        },
                    )
                    self.assertFalse(answer["display"]["changed"])

    def test_both_sides_fit_the_same_screen_detail(self):
        assert firmware is not None
        for vector in VECTORS["details"]:
            with self.subTest(vector["text"][:30]):
                self.assertEqual(screen_detail(vector["text"]), vector["detail"])
                self.assertEqual(
                    firmware.ask({"kind": "detail", "text": vector["text"]})["detail"],
                    vector["detail"],
                )
                detail = vector["detail"]
                self.assertLessEqual(len(detail), 64)
                TextRequest(text=detail)


class GeneratedMessageTests(unittest.TestCase):
    @settings(max_examples=400, deadline=None)
    @given(message=messages(), active=st.sampled_from([TURN, ""]))
    def test_firmware_and_server_agree_on_every_generated_command(
        self, message, active
    ):
        assert firmware is not None
        raw = json.dumps(message)
        answer = firmware.cloud(raw, active)
        expected = command_error(json.loads(raw), active)
        self.assertEqual(answer["code"] or None, expected, raw)
        self.assertEqual(answer["receipt"]["ok"], expected is None, raw)
        if expected is not None:
            self.assertFalse(answer["display"]["changed"], raw)

    @settings(max_examples=300, deadline=None)
    @given(text=st.text(max_size=300))
    def test_firmware_and_server_fit_every_generated_reply_the_same_way(self, text):
        assert firmware is not None
        detail = firmware.ask({"kind": "detail", "text": text})["detail"]
        self.assertEqual(detail, screen_detail(text), text)
        TextRequest(text=detail)


class BoundaryTests(unittest.IsolatedAsyncioTestCase):
    def sdk(self, answer):
        async def execute(command):
            return answer(command)

        return DeviceSDK("scope", TURN, execute, lambda: True)

    async def test_each_firmware_rejection_raises_its_code(self):
        for code, status in (
            ("turn_expired", 409),
            ("invalid_params", 422),
            ("unsupported", 400),
        ):
            with self.subTest(code):
                sdk = self.sdk(
                    lambda command, code=code: rejection(command.request_id, code)
                )
                with self.assertRaises(DeviceRejected) as raised:
                    await sdk.get_status()
                self.assertEqual(raised.exception.code, code)
                with self.assertRaises(HTTPException) as http:
                    await receipt(sdk.get_status())
                self.assertEqual(http.exception.status_code, status)

    async def test_old_or_malformed_rejections_are_not_success(self):
        for answer in (
            {"request_id": "x", "error": "invalid command"},
            {"request_id": REQUEST, "ok": False, "error": {"code": "busy"}},
        ):
            with self.subTest(answer=answer):
                sdk = self.sdk(lambda command, answer=answer: answer)
                with self.assertRaisesRegex(RuntimeError, "malformed"):
                    await sdk.get_status()

    async def test_a_rejection_for_another_request_is_not_trusted(self):
        sdk = self.sdk(lambda command: rejection(REQUEST, "turn_expired"))
        with self.assertRaisesRegex(RuntimeError, "does not match"):
            await sdk.get_status()

    def test_text_is_validated_raw_not_cleaned(self):
        for text in ("It’s 54", "**bold**" + "x" * 60, "two\nlines"):
            with self.subTest(text=text):
                if len(text) <= 64 and text.isascii() and text.isprintable():
                    TextRequest(text=text)
                else:
                    with self.assertRaises(ValidationError):
                        TextRequest(text=text)
        self.assertEqual(TextRequest(text="**bold**").text, "**bold**")

    def test_status_accepts_every_slate_state_and_nothing_past_follow_up(self):
        status = {
            "request_id": REQUEST,
            "operation": "get_status",
            "revision": 0,
            "color": "#ffffff",
            "radius": 27.0,
            "text": "",
            "custom": False,
        }
        for state in range(7):
            self.assertEqual(
                DeviceStatus.model_validate({**status, "state": state}).state, state
            )
        for state in (-1, 7):
            with self.assertRaises(ValidationError):
                DeviceStatus.model_validate({**status, "state": state})

    def test_reset_orb_is_not_a_command(self):
        with self.assertRaises(ValidationError):
            DeviceStatus.model_validate(
                {
                    "request_id": REQUEST,
                    "operation": "reset_orb",
                    "revision": 0,
                    "state": 0,
                    "color": "#ffffff",
                    "radius": 27.0,
                    "text": "",
                    "custom": False,
                }
            )
        self.assertEqual(
            command_error(
                {
                    "turn_id": TURN,
                    "request_id": REQUEST,
                    "operation": "reset_orb",
                    "arguments": {},
                },
                TURN,
            ),
            "unsupported",
        )

    def test_played_and_outcome_messages_follow_the_contract(self):
        Played.model_validate({"type": "played", "delivery_id": "d" * 64})
        for bad in ("", "d" * 65):
            with self.subTest(delivery_id=bad), self.assertRaises(ValidationError):
                Played.model_validate({"type": "played", "delivery_id": bad})
        self.assertEqual(
            outcome_message(TURN, "unable_to_continue"),
            {"type": "outcome", "turn_id": TURN, "kind": "unable_to_continue"},
        )
        with self.assertRaises(ValidationError):
            Outcome.model_validate({"type": "outcome", "turn_id": TURN, "kind": "done"})
        OrbRequest(color="#ABCDEF", radius=45)
        Approve.model_validate(
            {"type": "approve", "run_id": "r1", "request_id": "q1", "choice": "deny"}
        )
        self.assertEqual(
            ApprovalCleared(request_id="q1", reason="task_finished").model_dump(),
            {"type": "approval_cleared", "request_id": "q1", "reason": "task_finished"},
        )
        with self.assertRaises(ValidationError):
            ApprovalCleared(request_id="has space")
        with self.assertRaises(ValidationError):
            Approve.model_validate(
                {"type": "approve", "run_id": "r1", "request_id": "q1", "choice": "yes"}
            )


if __name__ == "__main__":
    unittest.main()
