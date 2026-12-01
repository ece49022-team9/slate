import unittest

from hypothesis import given, settings
from hypothesis import strategies as st
from slate.voice.client import Pause
from slate.voice.endpoint import (
    DANGLING,
    Endpoint,
    EndpointSettings,
    dangling,
    only_filler,
)
from slate.voice.session import asks


def pause(step: int, head: float) -> Pause:
    return Pause(step, (0.0, 0.0, head, 0.0))


class TranscriptTests(unittest.TestCase):
    def test_trailing_words_that_promise_more_keep_the_turn_open(self):
        for text in (
            "Add milk and",
            "Remind me to call, um",
            "Set a timer for",
            "Set a timer for 5",
            "Call five five five, two",
            "So",
            "Tell me about the",
            "Send it to my sister,",
            "Book a table for twenty",
            "What is seven plus",
            "Well, uh.",
            "I want to know...",
        ):
            with self.subTest(text=text):
                self.assertTrue(dangling(text))

    def test_finished_sentences_do_not_dangle(self):
        for text in (
            "",
            "Set a timer for ten minutes.",
            "What is seven plus five?",
            "Turn the lights off",
            "Is it going to rain tomorrow",
            "Set a timer for 5 minutes",
            "Okay.",
            "Okay",
        ):
            with self.subTest(text=text):
                self.assertFalse(dangling(text))

    def test_terminal_punctuation_settles_a_trailing_number(self):
        self.assertTrue(dangling("Set an alarm for 6"))
        self.assertFalse(dangling("Set an alarm for 6."))

    def test_filler_only_transcripts(self):
        for text in ("", "Uh.", "Hmm", "okay", "Um, uh.", "Mm-hmm."):
            with self.subTest(text=text):
                self.assertTrue(only_filler(text))
        for text in ("Yes.", "Okay, set it.", "Thanks", "Stop"):
            with self.subTest(text=text):
                self.assertFalse(only_filler(text))

    def test_a_reply_asks_when_its_spoken_text_ends_in_a_question(self):
        self.assertTrue(asks("It's 72 degrees. Want the hourly forecast?"))
        self.assertTrue(asks('Should I call "Mom?"'))
        self.assertTrue(asks("**Want me to book it?**"))
        self.assertFalse(asks("It's 72 degrees."))
        self.assertFalse(asks("Did it work? Yes, it did."))
        self.assertFalse(asks(""))


class EndpointTests(unittest.TestCase):
    def test_the_defaults_are_the_measured_operating_point(self):
        self.assertEqual(
            EndpointSettings(),
            EndpointSettings(
                head=2, done_at=0.5, resume_below=0.3, done_steps=2, warmup_steps=12
            ),
        )

    def test_hints_follow_words_and_the_pause_head_and_change_only_on_changes(self):
        endpoint = Endpoint(EndpointSettings(done_at=0.6, done_steps=1))
        steps = [
            ("pause", pause(5, 0.99), None),
            ("text", " Set", None),
            ("pause", pause(13, 0.1), "pending"),
            ("text", " a timer for", None),
            ("pause", pause(14, 0.9), None),
            ("text", " ten minutes.", "done"),
            ("pause", pause(15, 0.65), None),
            ("pause", pause(16, 0.4), None),
            ("pause", pause(17, 0.1), "pending"),
            ("pause", pause(18, 0.2), None),
            ("pause", pause(19, 0.7), "done"),
            ("text", " And", "pending"),
            ("pause", pause(20, 0.9), None),
        ]
        for kind, value, expected in steps:
            with self.subTest(kind=kind, value=value):
                got = (
                    endpoint.heard(value) if kind == "text" else endpoint.paused(value)
                )
                self.assertEqual(got, expected)

    def test_no_hint_until_the_pause_heads_arrive(self):
        endpoint = Endpoint()
        self.assertIsNone(endpoint.heard(" What is seven plus five?"))
        self.assertIsNone(endpoint.paused(pause(3, 0.9)))
        self.assertIsNone(endpoint.paused(pause(11, 0.9)))
        self.assertEqual(endpoint.paused(pause(12, 0.9)), "pending")
        self.assertEqual(endpoint.paused(pause(13, 0.9)), "done")

    def test_done_can_need_several_steps_in_a_row(self):
        endpoint = Endpoint(EndpointSettings(done_at=0.6, done_steps=3))
        endpoint.heard(" Turn the lights off.")
        self.assertEqual(endpoint.paused(pause(12, 0.7)), "pending")
        self.assertIsNone(endpoint.paused(pause(13, 0.7)))
        self.assertIsNone(endpoint.paused(pause(14, 0.5)))
        self.assertIsNone(endpoint.paused(pause(15, 0.7)))
        self.assertIsNone(endpoint.paused(pause(16, 0.7)))
        self.assertEqual(endpoint.paused(pause(17, 0.7)), "done")

    def test_a_missing_head_fails_loudly(self):
        endpoint = Endpoint(EndpointSettings(head=4))
        with self.assertRaisesRegex(ValueError, "head 4"):
            endpoint.paused(pause(20, 0.5))

    @settings(max_examples=300, deadline=None)
    @given(
        st.lists(
            st.one_of(
                st.tuples(st.just("pause"), st.floats(0, 1)),
                st.tuples(
                    st.just("text"),
                    st.sampled_from(
                        [
                            " set",
                            " a",
                            " timer.",
                            " and",
                            " um",
                            ",",
                            " five",
                            " please?",
                            " lights",
                            "",
                        ]
                        + [f" {word}" for word in sorted(DANGLING)[:8]]
                    ),
                ),
            ),
            max_size=60,
        ),
        st.sampled_from([0, 1, 2, 3]),
        st.floats(0.3, 0.9),
        st.integers(1, 3),
    )
    def test_hints_are_well_formed_for_any_stream(self, events, head, done_at, steps):
        endpoint = Endpoint(
            EndpointSettings(
                head=head, done_at=done_at, resume_below=done_at / 2, done_steps=steps
            )
        )
        sent = []
        step = 0
        for kind, value in events:
            if kind == "pause":
                step += 1
                heads = [0.0, 0.0, 0.0, 0.0]
                heads[head] = value
                hint = endpoint.paused(Pause(step, tuple(heads)))
            else:
                hint = endpoint.heard(value)
            if hint is None:
                continue
            self.assertIn(hint, ("pending", "done"))
            if sent:
                self.assertNotEqual(hint, sent[-1])
            else:
                self.assertTrue(endpoint.text.strip())
            if hint == "done":
                self.assertFalse(dangling(endpoint.text))
                self.assertGreaterEqual(endpoint.chance, done_at / 2)
            sent.append(hint)
        if endpoint.state == "done":
            self.assertFalse(dangling(endpoint.text))
        self.assertEqual(endpoint.state, sent[-1] if sent else None)


if __name__ == "__main__":
    unittest.main()
