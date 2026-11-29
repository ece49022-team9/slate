"""Run the actual haptics.cpp against fakes to check the conversation lockout."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIRMWARE = ROOT / "firmware/main"
FAKES = ROOT / "tests/haptics_fakes"


@unittest.skipUnless(shutil.which("g++"), "host C++ compiler unavailable")
class HapticsFirmwareTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory(prefix="slate-haptics-")
        cls.addClassCleanup(cls.directory.cleanup)
        cls.binary = Path(cls.directory.name) / "haptics"
        subprocess.run(
            [
                "g++",
                "-std=c++17",
                "-Wall",
                "-Wextra",
                "-Werror",
                f"-I{FAKES}",
                f"-I{FIRMWARE}",
                "-DSLATE_BOARD_S3",
                "-DHAPTICS_ENABLED=1",
                str(FAKES / "haptics_test.cpp"),
                str(FIRMWARE / "haptics.cpp"),
                "-o",
                str(cls.binary),
            ],
            check=True,
            capture_output=True,
            text=True,
        )

    def test_scenarios(self):
        for scenario in (
            "missing",
            "idle-cues",
            "conversation-silent",
            "live-call",
            "stops-mid-effect",
            "quiet-tail",
            "tail-then-conversation",
            "speaker-test",
            "shutdown",
        ):
            with self.subTest(scenario=scenario):
                result = subprocess.run(
                    [str(self.binary), scenario],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
