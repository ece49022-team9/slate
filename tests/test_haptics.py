import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class HapticCues(unittest.TestCase):
    def test_every_gesture_and_outcome_has_its_own_pattern(self):
        header = (ROOT / "firmware/main/haptics.h").read_text()
        source = (ROOT / "firmware/main/haptics.cpp").read_text()
        cues = re.findall(
            r"^\s+([A-Z_]+),?$",
            header.split("enum class HapticCue")[1].split("};")[0],
            re.M,
        )
        patterns = dict(
            re.findall(r"case HapticCue::([A-Z_]+): return \{\{([0-9, ]+)\}\};", source)
        )
        self.assertEqual(set(cues), set(patterns))
        self.assertEqual(len(set(patterns.values())), len(patterns), patterns)

    def test_cues_are_wired_only_where_the_driver_exists(self):
        ini = (ROOT / "firmware/platformio.ini").read_text()
        pcb = ini.split("[env:slate-s3-pcb]")[1].split("[env:")[0]
        self.assertIn("-DSLATE_HAPTICS", pcb)
        self.assertIn("+<haptics.cpp>", pcb)
        board = ini.split("[env:slate-s3-voice-test-tft]")[1].split("[env:")[0]
        self.assertNotIn("SLATE_HAPTICS", board)


if __name__ == "__main__":
    unittest.main()
