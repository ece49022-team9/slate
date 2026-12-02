import json
import math
import shutil
import tempfile
import unittest
from pathlib import Path

import numpy as np
from hypothesis import given, settings
from hypothesis import strategies as st
from slate.wake_replay import (
    FEATURES,
    HOP_SAMPLES,
    WAKE_TRACE_ARMED,
    WAKE_TRACE_HEARD,
    WAKE_TRACE_INFERRED,
    WAKE_TRACE_PCM,
    WAKE_TRACE_SPEAKING,
    WAKE_TRACE_VALID,
    ReplayHost,
    evaluate_model_on_trace,
    load_trace_file,
    parse_trace_lines,
    save_trace_jsonl,
    summarize_pcm_and_features,
    verify_trace,
)

ROOT = Path(__file__).resolve().parents[1]
MODEL = ROOT / "firmware/wake/hey_slate.tflite"
host: ReplayHost | None = None


def setUpModule() -> None:
    global host
    host = ReplayHost()


def tearDownModule() -> None:
    if host is not None:
        host.close()


def replay() -> ReplayHost:
    assert host is not None
    return host


def synth_hops(
    count: int, include_speaking: bool = False
) -> list[tuple[bool, bool, list[int]]]:
    out = []
    for h in range(count):
        speaking = include_speaking and (35 <= h < 50)
        armed = (not speaking) and not (60 <= h < 85)
        samples = [
            int(
                4500.0
                * math.sin(2.0 * math.pi * 440.0 * (h * HOP_SAMPLES + i) / 16000.0)
                + 1800.0
                * math.cos(2.0 * math.pi * 1900.0 * (h * HOP_SAMPLES + i) / 16000.0)
            )
            for i in range(HOP_SAMPLES)
        ]
        out.append((armed, speaking, samples))
    return out


class BitExactReplayTest(unittest.TestCase):
    def test_simulated_board_trace_replays_bit_for_bit_with_speaking_and_pcm(
        self,
    ) -> None:
        r = replay()
        r.load(MODEL, cutoff=242, window=4, warmup=20)
        hops = synth_hops(140, include_speaking=True)
        for include_pcm in (False, True):
            wire_lines = r.simulate_trace(epoch=7, include_pcm=include_pcm, hops=hops)
            session = parse_trace_lines(wire_lines)
            self.assertEqual(len(session.epochs), 1)
            report = verify_trace(session, MODEL, host=r)
            self.assertTrue(report["bit_exact"], report)
            ep = report["epochs"][0]
            self.assertEqual(ep["hops"], 140)
            self.assertEqual(ep["max_prob_diff"], 0)
            self.assertEqual(ep["max_avg_diff"], 0)
            self.assertEqual(ep["heard_mismatches"], 0)
            if include_pcm:
                self.assertIsNotNone(ep["pcm_frontend"])
                self.assertEqual(ep["pcm_frontend"]["feature_max_abs_diff"], 0)
                self.assertEqual(ep["pcm_frontend"]["pcm_prob_max_abs_diff"], 0)
        disarmed_hops = [
            h for h in session.epochs[0].hops if not h.armed and not h.speaking
        ]
        self.assertEqual(len(disarmed_hops), 25)
        self.assertTrue(all(h.valid and not h.inferred for h in disarmed_hops))
        rearmed_hops = [h for h in session.epochs[0].hops if h.seq >= 85 and h.inferred]
        self.assertGreaterEqual(len(rearmed_hops), 10)

    def test_large_2500_hop_pcm_and_feature_replay_never_deadlocks(self) -> None:
        r = replay()
        r.load(MODEL, cutoff=242, window=4, warmup=20)
        hops = synth_hops(2500, include_speaking=True)
        wire_lines = r.simulate_trace(epoch=11, include_pcm=True, hops=hops)
        session = parse_trace_lines(wire_lines)
        report = verify_trace(session, MODEL, host=r)
        self.assertTrue(report["bit_exact"], report)
        self.assertEqual(report["epochs"][0]["hops"], 2500)

    def test_model_path_with_spaces_and_repeated_loads_succeed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="slate space dir ") as tmp:
            spaced_dir = Path(tmp) / "sub folder with spaces"
            spaced_dir.mkdir(parents=True, exist_ok=True)
            m1 = spaced_dir / "hey slate copy.tflite"
            shutil.copy2(MODEL, m1)
            m2 = spaced_dir / "padded larger copy.tflite"
            m2.write_bytes(MODEL.read_bytes() + b"\x00" * 65536)
            r = replay()
            info1 = r.load(m1, cutoff=242, window=4, warmup=20)
            self.assertEqual(info1["model_size"], MODEL.stat().st_size)
            info2 = r.load(m2, cutoff=242, window=4, warmup=20)
            self.assertEqual(info2["model_size"], MODEL.stat().st_size + 65536)
            r.load(MODEL, cutoff=242, window=4, warmup=20)

    def test_multi_epoch_reboot_reuse_and_jsonl_persistence_roundtrip(self) -> None:
        r = replay()
        r.load(MODEL, cutoff=242, window=4, warmup=10)
        ep1 = r.simulate_trace(epoch=1, include_pcm=False, hops=synth_hops(50))
        ep2 = r.simulate_trace(epoch=1, include_pcm=True, hops=synth_hops(45))
        timed = [(i * 0.01, line) for i, line in enumerate([*ep1, *ep2])]
        trials = [
            {
                "kind": "wake",
                "text": "hey slate",
                "voice": "Alice",
                "started": 0.0,
                "ended": 0.4,
            }
        ]
        with tempfile.TemporaryDirectory(prefix="slate-trace-") as tmp:
            path = Path(tmp) / "capture.jsonl"
            save_trace_jsonl(path, timed, trials)
            loaded = load_trace_file(path)
            report = verify_trace(loaded, MODEL, host=r)
            self.assertTrue(report["bit_exact"], report)
            self.assertEqual(len(report["epochs"]), 2)
            eval_res = evaluate_model_on_trace(loaded, MODEL, host=r)
            self.assertTrue(eval_res["trace_clean"])
            self.assertTrue(eval_res["fits_board_arena"])
            self.assertEqual(eval_res["wake_count"], 1)


class AdversarialTraceMutationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.r = replay()
        self.r.load(MODEL, cutoff=242, window=4, warmup=10)
        self.clean_lines = self.r.simulate_trace(
            epoch=3, include_pcm=True, hops=synth_hops(40)
        )

    def test_corrupted_feature_character_is_rejected_by_crc(self) -> None:
        mutated = list(self.clean_lines)
        idx = 10
        pos = mutated[idx].index("feat=") + 6
        ch = "A" if mutated[idx][pos] != "A" else "B"
        mutated[idx] = mutated[idx][:pos] + ch + mutated[idx][pos + 1 :]
        session = parse_trace_lines(mutated)
        report = verify_trace(session, MODEL, host=self.r)
        self.assertFalse(report["bit_exact"])
        self.assertEqual(report["epochs"][0]["crc_errors"], 1)

    def test_stripped_pcm_tail_is_rejected_by_flags_and_crc(self) -> None:
        mutated = list(self.clean_lines)
        mutated[8] = mutated[8].split(" pcm=")[0]
        session = parse_trace_lines(mutated)
        report = verify_trace(session, MODEL, host=self.r)
        self.assertFalse(report["bit_exact"])
        self.assertEqual(report["epochs"][0]["crc_errors"], 1)

    def test_dropped_hop_line_is_caught_by_seq_gap_and_end_count(self) -> None:
        mutated = self.clean_lines[:15] + self.clean_lines[16:]
        session = parse_trace_lines(mutated)
        report = verify_trace(session, MODEL, host=self.r)
        self.assertFalse(report["bit_exact"])
        self.assertGreaterEqual(report["epochs"][0]["seq_gaps"], 1)
        self.assertFalse(report["epochs"][0]["hops_match_end"])

    def test_missing_trace_end_line_fails_bit_exact(self) -> None:
        session = parse_trace_lines(self.clean_lines[:-1])
        report = verify_trace(session, MODEL, host=self.r)
        self.assertFalse(report["bit_exact"])
        self.assertFalse(report["epochs"][0]["ended"])

    def test_concatenated_trace_end_and_perf_line_is_flagged_malformed(self) -> None:
        perf = (
            "slate.wake.perf: inferences=10 infer_us=1200/1500 frontend_us=280/350 "
            "cpu=5.80% skipped=0 floor_db=-52.1 dropped=0 stack=8000 "
            "psram_free=7900000 internal_free=60000"
        )
        mutated = [*self.clean_lines[:-1], self.clean_lines[-1].rstrip() + perf]
        session = parse_trace_lines(mutated)
        report = verify_trace(session, MODEL, host=self.r)
        self.assertFalse(report["bit_exact"])
        self.assertGreaterEqual(session.malformed_lines, 1)

    def test_perf_dropped_hops_fails_bit_exact(self) -> None:
        perf = (
            "slate.wake.perf: inferences=10 infer_us=1200/1500 frontend_us=280/350 "
            "cpu=5.80% skipped=0 floor_db=-52.1 dropped=2 stack=8000 "
            "psram_free=7900000 internal_free=60000"
        )
        session = parse_trace_lines([*self.clean_lines, perf])
        report = verify_trace(session, MODEL, host=self.r)
        self.assertFalse(report["bit_exact"])
        self.assertEqual(report["dropped_hops"], 2)

    def test_zero_inference_short_epoch_fails_bit_exact(self) -> None:
        short_lines = self.r.simulate_trace(
            epoch=9, include_pcm=False, hops=synth_hops(3)
        )
        session = parse_trace_lines(short_lines)
        report = verify_trace(session, MODEL, host=self.r)
        self.assertFalse(report["bit_exact"])
        self.assertEqual(report["epochs"][0]["inferred_hops"], 0)

    def test_missing_begin_header_marks_epoch_unanchored(self) -> None:
        session = parse_trace_lines(self.clean_lines[1:])
        report = verify_trace(session, MODEL, host=self.r)
        self.assertFalse(report["bit_exact"])
        self.assertFalse(report["epochs"][0]["anchored"])

    def test_single_lsb_probability_tamper_fails_replay(self) -> None:
        session = parse_trace_lines(self.clean_lines)
        inferred_hops = [h for h in session.epochs[0].hops if h.inferred]
        self.assertTrue(inferred_hops)
        target = inferred_hops[0]
        target.prob = (target.prob + 1) % 256
        report = verify_trace(session, MODEL, host=self.r)
        self.assertFalse(report["bit_exact"])
        self.assertGreaterEqual(report["epochs"][0]["prob_mismatches"], 1)
        self.assertEqual(report["epochs"][0]["max_prob_diff"], 1)

    def test_wrong_model_bytes_fail_model_crc_check(self) -> None:
        with tempfile.TemporaryDirectory(prefix="slate-bad-model-") as tmp:
            tampered = bytearray(MODEL.read_bytes())
            tampered[-1] ^= 0x01
            bad_model = Path(tmp) / "tampered.tflite"
            bad_model.write_bytes(bytes(tampered))
            session = parse_trace_lines(self.clean_lines)
            report = verify_trace(session, bad_model, host=self.r)
            self.assertFalse(report["bit_exact"])
            self.assertFalse(report["epochs"][0]["model_matches"])


class StatsAndSelectionHelpersTest(unittest.TestCase):
    def test_summarize_handles_int16_min_and_empty_pcm_features(self) -> None:
        pcm = np.array([-32768, 0, 1000, -32768] * 40, dtype=np.int16)
        feats = np.full((4, 40), -20, dtype=np.int8)
        stats = summarize_pcm_and_features(pcm, feats)
        self.assertEqual(stats["peak"], 32768)
        feat_only = summarize_pcm_and_features(np.zeros(0, dtype=np.int16), feats)
        self.assertEqual(feat_only["feat_low_0_9_mean"], -20.0)
        self.assertNotIn("peak", feat_only)

    def test_capture_selection_covers_all_voices_and_forbidden_decoys(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "wake_replay_cli", ROOT / "scripts/wake_replay.py"
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        manifest = json.loads((ROOT / "tests/wake_clips/manifest.json").read_text())
        selected = mod.select_capture_clips(manifest, limit_wake=8, limit_decoy=10)
        wakes = [c for c in selected if c["kind"] == "wake"]
        decoys = [c for c in selected if c["kind"] == "decoy"]
        self.assertEqual(len({w["voice"] for w in wakes}), 8)
        forbidden = {"hey Siri", "hey Google", "Alexa", "today's date", "hey there"}
        self.assertTrue(forbidden <= {d["text"] for d in decoys})


class CppWireFormatterPropertyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from tests.test_wake import Harness

        cls._harness = Harness()

    @settings(max_examples=80, deadline=None)
    @given(
        epoch=st.integers(0, 0xFFFFFFFF),
        seq=st.integers(0, 0xFFFFFFFF),
        valid=st.booleans(),
        inferred=st.booleans(),
        heard=st.booleans(),
        armed=st.booleans(),
        has_pcm=st.booleans(),
        speaking=st.booleans(),
        step=st.integers(0, 15),
        prob=st.integers(0, 255),
        avg=st.integers(0, 255),
        features=st.lists(st.integers(-128, 127), min_size=FEATURES, max_size=FEATURES),
        pcm=st.lists(
            st.integers(-32768, 32767), min_size=HOP_SAMPLES, max_size=HOP_SAMPLES
        ),
    )
    def test_firmware_cpp_formatter_roundtrips_through_python_parser(
        self,
        epoch,
        seq,
        valid,
        inferred,
        heard,
        armed,
        has_pcm,
        speaking,
        step,
        prob,
        avg,
        features,
        pcm,
    ) -> None:
        flags = (
            (WAKE_TRACE_VALID if valid else 0)
            | (WAKE_TRACE_INFERRED if inferred else 0)
            | (WAKE_TRACE_HEARD if heard else 0)
            | (WAKE_TRACE_ARMED if armed else 0)
            | (WAKE_TRACE_PCM if has_pcm else 0)
            | (WAKE_TRACE_SPEAKING if speaking else 0)
        )
        args = [epoch, seq, flags, step, prob, avg]
        if valid:
            args += features
        if has_pcm:
            args += pcm
        lines = self.__class__._harness.run("trace_hop", args)
        self.assertEqual(len(lines), 1)
        parsed = parse_trace_lines(lines)
        self.assertEqual(parsed.malformed_lines, 0)
        self.assertEqual(len(parsed.epochs), 1)
        ep = parsed.epochs[0]
        self.assertEqual(ep.crc_errors, 0)
        self.assertEqual(len(ep.hops), 1)
        hop = ep.hops[0]
        self.assertEqual(hop.epoch, epoch)
        self.assertEqual(hop.seq, seq)
        self.assertEqual(hop.flags, flags)
        self.assertEqual(hop.speaking, speaking)
        self.assertEqual(hop.step, step)
        self.assertEqual(hop.prob, prob)
        self.assertEqual(hop.avg, avg)
        self.assertEqual(hop.features, features if valid else None)
        self.assertEqual(hop.pcm, pcm if has_pcm else None)

    @classmethod
    def tearDownClass(cls) -> None:
        if hasattr(cls, "_harness"):
            cls._harness.close()
            delattr(cls, "_harness")


if __name__ == "__main__":
    unittest.main()
