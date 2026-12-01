import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from turn_board_test import (  # noqa: E402
    echo_report,
    first,
    latest,
    transitions,
    verdict,
)


class TurnBoardParsing(unittest.TestCase):
    def test_transitions_and_first_match(self):
        lines = [
            (1.0, "slate.turn: IDLE -> LISTENING origin=wake"),
            (2.5, "slate.turn: LISTENING -> THINKING origin=wake"),
            (6.0, "slate.turn: SPEAKING -> FOLLOW_UP origin=wake"),
            (7.0, "slate.turn: FOLLOW_UP -> LISTENING origin=follow_up"),
        ]
        self.assertEqual(len(transitions(lines)), 4)
        self.assertEqual(first(lines, 0.0, None, "LISTENING"), (1.0, "wake"))
        self.assertEqual(
            first(lines, 2.0, "FOLLOW_UP", "LISTENING", "follow_up"), (7.0, "follow_up")
        )
        self.assertIsNone(first(lines, 8.0, None, "LISTENING"))

    def test_window_close_times_the_latest_window(self):
        lines = [
            (6.0, "slate.turn: SPEAKING -> FOLLOW_UP origin=wake"),
            (7.0, "slate.turn: FOLLOW_UP -> LISTENING origin=follow_up"),
            (20.0, "slate.turn: SPEAKING -> FOLLOW_UP origin=follow_up"),
            (25.3, "slate.turn: FOLLOW_UP -> IDLE origin=none"),
        ]
        self.assertEqual(latest(lines, "FOLLOW_UP"), 20.0)

    def test_echo_report_finds_the_level_above_the_room_and_the_delay(self):
        lines = [(0.0, "slate.echo: tone 2000 starts at 1000 ms")]
        for t in range(0, 1000, 20):
            lines.append((0.0, f"slate.echo: t={t} level_db=-52.0 playing=0"))
        for t in range(1000, 2500, 20):
            level = -30.0 if 1040 <= t < 1500 else -51.0
            lines.append((0.0, f"slate.echo: t={t} level_db={level} playing=1"))
        report = echo_report(lines)
        self.assertTrue(report["measured"])
        self.assertEqual(report["room_median_db"], -52.0)
        tone = report["tones"][0]
        self.assertEqual(tone["rise_ms"], 40)
        self.assertAlmostEqual(tone["above_room_db"], 22.0)
        self.assertEqual(tone["decay_after_tone_ms"], 0)

    def test_verdict(self):
        turn = {
            "name": "follow-up without the wake word",
            "voice": "Bella",
            "started": True,
            "origin": "follow_up",
            "speech_end_to_listening_s": -0.8,
            "speech_end_to_thinking_s": 0.7,
            "thinking_to_reply_audio_s": 1.2,
            "speech_end_to_reply_audio_s": 1.9,
            "follow_up_opened": True,
            "notes": [],
        }
        report = {
            "turns": [turn],
            "window_close_s": [5.4],
            "button": {"stop_s": 0.05},
            "muted": {"wake_opened_mic_while_muted": False},
            "mid_sentence": {"held_turn_split_by_the_pause": False},
        }
        result = verdict(report)
        self.assertTrue(result["passed"], result)
        report["muted"]["wake_opened_mic_while_muted"] = True
        self.assertFalse(verdict(report)["passed"])


if __name__ == "__main__":
    unittest.main()
