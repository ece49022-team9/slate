import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "wake_board_test", ROOT / "scripts/wake_board_test.py"
)
assert SPEC is not None and SPEC.loader is not None
board_test = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(board_test)
Trial = board_test.Trial
Turn = board_test.Turn


def wake_trials(heard: int, total: int) -> list:
    return [
        Trial("wake", "hey slate", "Samantha", 165, heard=i < heard)
        for i in range(total)
    ]


def decoy_trials(accepted: list[str], total: int) -> list:
    trials = [Trial("decoy", f"decoy {i}", "Daniel", 185) for i in range(total)]
    for i, text in enumerate(accepted):
        trials[i].text = text
        trials[i].heard = True
    return trials


def good_turn() -> object:
    return Turn("Samantha", listen_after_wake=0.6, ended_after_speech=1.4)


class ScoreTest(unittest.TestCase):
    def test_a_detection_inside_the_window_counts_and_keeps_the_best_score(
        self,
    ) -> None:
        trial = Trial("wake", "hey slate", "Samantha", 165, started=10.0, ended=11.0)
        lines = [
            (9.0, "slate.wake: heard hey slate (test mode, no turn)"),
            (10.5, "slate.wake.score: 0.41"),
            (11.4, "slate.wake.score: 0.99"),
            (11.5, "slate.wake: heard hey slate (test mode, no turn)"),
        ]
        scored = board_test.score_trial(trial, lines, 2.0)
        self.assertTrue(scored.heard)
        self.assertEqual(scored.score, 0.99)

    def test_a_detection_before_the_phrase_is_not_credited(self) -> None:
        trial = Trial("wake", "hey slate", "Samantha", 165, started=10.0, ended=11.0)
        lines = [
            (9.5, "slate.wake: heard hey slate"),
            (14.0, "slate.wake: heard hey slate"),
        ]
        self.assertFalse(board_test.score_trial(trial, lines, 2.0).heard)

    def test_turn_timing_and_mic_order(self) -> None:
        lines = [
            (20.4, "slate.state: 1"),
            (20.6, "slate.mic: 8000 samples, rms=300, peak=900"),
            (23.1, "slate.state: 3"),
            (25.0, "slate.state: 4"),
        ]
        turn = board_test.score_turn(
            Turn("Samantha"), lines, wake_end=20.0, speech_end=22.0
        )
        self.assertEqual(turn.listen_after_wake, 0.4)
        self.assertEqual(turn.ended_after_speech, 1.1)
        self.assertFalse(turn.mic_before_listen)

    def test_mic_audio_before_listening_is_flagged(self) -> None:
        lines = [(19.0, "slate.mic: 8000 samples"), (20.4, "slate.state: 1")]
        turn = board_test.score_turn(
            Turn("Samantha"), lines, wake_end=20.0, speech_end=22.0
        )
        self.assertTrue(turn.mic_before_listen)

    def test_offline_turn_counts_request_ended_line(self) -> None:
        lines = [
            (20.44, "slate.state: 1"),
            (23.10, "slate.wake: request ended after 2.5 s"),
            (23.12, "slate.state: 0"),
        ]
        turn = board_test.score_turn(
            Turn("Karen"), lines, wake_end=20.0, speech_end=22.0
        )
        self.assertEqual(turn.listen_after_wake, 0.44)
        self.assertEqual(turn.ended_after_speech, 1.1)
        self.assertFalse(turn.mic_before_listen)


class VerdictTest(unittest.TestCase):
    def passing(self, **changes) -> dict:
        values = {
            "trials": wake_trials(22, 24) + decoy_trials(["hey slay"], 40),
            "talk_accepts": 0,
            "turns": [good_turn() for _ in range(3)],
            "muted": 0,
            "perf": [(2.5, 0), (2.7, 0)],
        }
        values.update(changes)
        return board_test.verdict(
            values["trials"],
            values["talk_accepts"],
            values["turns"],
            values["muted"],
            values["perf"],
        )

    def test_a_good_run_passes(self) -> None:
        result = self.passing()
        self.assertTrue(result["passed"], result["checks"])

    def test_too_many_misses_fail(self) -> None:
        result = self.passing(trials=wake_trials(17, 24) + decoy_trials([], 40))
        self.assertFalse(result["checks"]["wake word detected"])

    def test_any_forbidden_decoy_fails(self) -> None:
        result = self.passing(
            trials=wake_trials(24, 24) + decoy_trials(["hey Siri"], 40)
        )
        self.assertFalse(result["checks"]["decoys rejected"])
        self.assertEqual(result["forbidden_decoys_accepted"], ["hey Siri"])

    def test_three_ordinary_decoys_fail(self) -> None:
        accepted = ["hey slay", "hey Kate", "hey state"]
        result = self.passing(trials=wake_trials(24, 24) + decoy_trials(accepted, 40))
        self.assertFalse(result["checks"]["decoys rejected"])

    def test_a_slow_or_unfinished_turn_fails(self) -> None:
        slow = Turn("Samantha", listen_after_wake=2.0, ended_after_speech=1.0)
        unfinished = Turn("Daniel", listen_after_wake=0.5, ended_after_speech=None)
        result = self.passing(turns=[good_turn(), slow, unfinished])
        self.assertFalse(result["checks"]["turns start and end on their own"])

    def test_mic_before_the_wake_word_fails(self) -> None:
        leaky = Turn("Samantha", 0.5, 1.0, mic_before_listen=True)
        result = self.passing(turns=[good_turn(), good_turn(), leaky])
        self.assertFalse(result["checks"]["turns start and end on their own"])

    def test_a_detection_while_muted_fails(self) -> None:
        self.assertFalse(self.passing(muted=1)["checks"]["mute blocks the wake word"])

    def test_missing_perf_or_dropped_audio_fails(self) -> None:
        self.assertFalse(self.passing(perf=[])["checks"]["wake task cpu and audio"])
        self.assertFalse(
            self.passing(perf=[(2.0, 3)])["checks"]["wake task cpu and audio"]
        )
        self.assertTrue(
            self.passing(perf=[(14.5, 0)])["checks"]["wake task cpu and audio"]
        )
        self.assertFalse(
            self.passing(perf=[(20.5, 0)])["checks"]["wake task cpu and audio"]
        )

    def test_does_no_harm_screen_frame_rate_and_wifi_checks(self) -> None:
        ok = board_test.verdict(
            wake_trials(22, 24) + decoy_trials([], 40),
            0,
            [good_turn() for _ in range(3)],
            0,
            [(13.5, 0)],
            screen_frames=[4800, 5100, 5200],
            wake_off_frames=[4700, 4900],
            turn_frames=[52205],
            link_faults=0,
        )
        self.assertTrue(ok["passed"], ok["checks"])
        self.assertEqual(ok["turn_frame_avg_us_max"], 52205)
        wake_slowdown = board_test.verdict(
            wake_trials(22, 24) + decoy_trials([], 40),
            0,
            [good_turn() for _ in range(3)],
            0,
            [(13.5, 0)],
            screen_frames=[16500, 17000, 17200],
            wake_off_frames=[4800, 4900],
            link_faults=0,
        )
        self.assertFalse(wake_slowdown["checks"]["screen and wifi unaffected"])
        missing_baseline = board_test.verdict(
            wake_trials(22, 24) + decoy_trials([], 40),
            0,
            [good_turn() for _ in range(3)],
            0,
            [(13.5, 0)],
            screen_frames=[4800, 5100],
            wake_off_frames=[],
            link_faults=0,
        )
        self.assertFalse(missing_baseline["checks"]["screen and wifi unaffected"])
        slow_screen = board_test.verdict(
            wake_trials(22, 24) + decoy_trials([], 40),
            0,
            [good_turn() for _ in range(3)],
            0,
            [(13.5, 0)],
            screen_frames=[35000, 36000],
            link_faults=0,
        )
        self.assertFalse(slow_screen["checks"]["screen and wifi unaffected"])
        faulty_link = board_test.verdict(
            wake_trials(22, 24) + decoy_trials([], 40),
            0,
            [good_turn() for _ in range(3)],
            0,
            [(13.5, 0)],
            screen_frames=[4800],
            link_faults=1,
        )
        self.assertFalse(faulty_link["checks"]["screen and wifi unaffected"])
        low_internal = board_test.verdict(
            wake_trials(22, 24) + decoy_trials([], 40),
            0,
            [good_turn() for _ in range(3)],
            0,
            [(13.5, 0)],
            screen_frames=[4800],
            link_faults=0,
            internal_free_min=20000,
        )
        self.assertFalse(low_internal["checks"]["screen and wifi unaffected"])

    def test_the_plan_covers_every_voice_rate_and_decoy(self) -> None:
        trials = board_test.plan(4)
        wake = [t for t in trials if t.kind == "wake"]
        decoys = [t for t in trials if t.kind == "decoy"]
        self.assertEqual(
            len(wake), len(board_test.WAKE_VOICES) * len(board_test.WAKE_VARIANTS)
        )
        self.assertEqual({t.voice for t in wake}, set(board_test.WAKE_VOICES))
        self.assertEqual({t.text for t in decoys}, set(board_test.DECOYS))
        self.assertTrue(
            set(board_test.PASS["never_accepted"]) <= set(board_test.DECOYS)
        )
        say_trials = board_test.plan(4, use_say=True)
        say_wake = [t for t in say_trials if t.kind == "wake"]
        self.assertEqual(
            len(say_wake),
            len(board_test.SAY_WAKE_VOICES) * len(board_test.WAKE_RATES),
        )

    def test_pinned_voice_split_and_natural_clips_are_disjoint_and_valid(self) -> None:
        import json
        import wave

        voices = json.loads((ROOT / "firmware/wake/voices.json").read_text())
        held_out = {v["name"] for v in voices["held_out_voices"]}
        train = {v["name"] for v in voices["train_voices"]}
        self.assertEqual(len(held_out), 8)
        self.assertEqual(len(train), 13)
        self.assertEqual(held_out & train, set())

        manifest_path = ROOT / "tests/wake_clips/manifest.json"
        manifest = json.loads(manifest_path.read_text())
        self.assertEqual(set(manifest["held_out_voices"]), held_out)
        for group in ("wake", "decoys", "talk", "turn_queries"):
            for item in manifest[group]:
                self.assertIn(item["voice"], held_out)
                self.assertNotIn(item["voice"], train)
                wav_path = manifest_path.parent / item["file"]
                self.assertTrue(wav_path.exists(), wav_path)
                with wave.open(str(wav_path), "rb") as w:
                    self.assertEqual(w.getnchannels(), 1)
                    self.assertEqual(w.getsampwidth(), 2)
                    self.assertEqual(w.getframerate(), 16000)
                    self.assertGreater(w.getnframes(), 4000)


if __name__ == "__main__":
    unittest.main()
