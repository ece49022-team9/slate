import random
import sys
import unittest

from hypothesis import given, settings
from hypothesis import strategies as st
from slate.board import ROOT

sys.path.insert(0, str(ROOT / "scripts"))

import profile_turns


def turn(kind: str, reply: str, **fields) -> dict:
    base = {
        "kind": kind,
        "said": "",
        "expect": "",
        "reply": reply,
        "outcome": "completed",
        "tools": [],
        "approval_ms": None,
        "transcript_ms": 400,
        "first_words_ms": 3000,
        "first_audio_ms": 3500,
    }
    return {**base, **fields}


class ProfileTurnsTest(unittest.TestCase):
    def test_every_run_asks_each_spoken_turn_type_once(self):
        kinds = [ask.kind for ask in profile_turns.asks(0, random.Random(1))]
        self.assertEqual(sorted(kinds), sorted(set(profile_turns.KINDS) - {"recall"}))

    @settings(deadline=None)
    @given(st.integers(min_value=0, max_value=50), st.integers())
    def test_quick_answers_expect_the_true_sum(self, run, seed):
        quick = profile_turns.asks(run, random.Random(seed))[0]
        a, b = quick.said.removeprefix("What is ").removesuffix("?").split(" plus ")
        self.assertEqual(
            int(quick.expect), profile_turns.NUMBERS[a] + profile_turns.NUMBERS[b]
        )

    @settings(deadline=None)
    @given(st.integers(min_value=0, max_value=50), st.integers())
    def test_stores_speak_the_digits_they_expect_back(self, run, seed):
        store = next(
            ask
            for ask in profile_turns.asks(run, random.Random(seed))
            if ask.kind == "store"
        )
        self.assertIn(" ".join(store.expect), store.said)

    def test_a_store_counts_only_when_the_memory_tool_ran(self):
        self.assertTrue(
            profile_turns.correct(turn("store", "Saved.", tools=["memory"]))
        )
        self.assertFalse(profile_turns.correct(turn("store", "I'll remember that.")))

    def test_a_device_action_counts_only_with_device_code_and_the_color(self):
        said = "Make the orb red."
        code = ["mcp__slate_device__execute_device_code"]
        self.assertTrue(
            profile_turns.correct(
                turn("device_action", "The orb is red.", said=said, tools=code)
            )
        )
        self.assertFalse(
            profile_turns.correct(
                turn("device_action", "Did you mean make the orb red?", said=said)
            )
        )

    def test_the_table_counts_turns_over_ten_seconds_and_missing_audio(self):
        rows = profile_turns.table(
            [
                turn("quick", "12", expect="12", first_audio_ms=3000),
                turn("quick", "12", expect="12", first_audio_ms=10_500),
                turn("quick", "12", expect="12", first_audio_ms=None),
            ]
        ).splitlines()
        self.assertEqual(
            rows[2],
            "| quick | 3 | 0.4 (0.4 to 0.4) | 3.0 (3.0 to 3.0) "
            "| 6.8 (3.0 to 10.5) | 2 | 3/3 |",
        )


if __name__ == "__main__":
    unittest.main()
