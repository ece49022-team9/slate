import importlib.util
import unittest
from pathlib import Path

import numpy as np
from hypothesis import given, settings
from hypothesis import strategies as st

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "wake_board_capture", ROOT / "scripts/wake_board_capture.py"
)
assert SPEC is not None and SPEC.loader is not None
capture = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(capture)


class FrameParserTest(unittest.TestCase):
    @settings(max_examples=100, deadline=None)
    @given(
        st.lists(
            st.one_of(
                st.tuples(
                    st.just("line"),
                    st.text(
                        alphabet=st.characters(min_codepoint=32, max_codepoint=126),
                        min_size=1,
                        max_size=40,
                    ),
                ),
                st.tuples(st.just("audio"), st.binary(min_size=2, max_size=640)),
            ),
            max_size=20,
        ),
        st.lists(st.integers(1, 50), min_size=1, max_size=30),
    )
    def test_interleaved_text_and_audio_survives_arbitrary_chunking(
        self, items, chunks
    ) -> None:
        stream = bytearray()
        want_lines = []
        want_audio = []
        for kind, payload in items:
            if kind == "line":
                stream += (payload + "\n").encode()
                want_lines.append(payload)
            else:
                size = len(payload)
                stream += bytes([0, size & 0xFF, (size >> 8) & 0xFF]) + payload
                want_audio.append(payload)
        parser = capture.FrameParser()
        at = 0
        idx = 0
        while at < len(stream):
            step = chunks[idx % len(chunks)]
            parser.feed(bytes(stream[at : at + step]), float(idx))
            at += step
            idx += 1
        self.assertEqual([line for _, line in parser.lines], want_lines)
        self.assertEqual(b"".join(parser.audio), b"".join(want_audio))


class SweepDeconvolutionTest(unittest.TestCase):
    def test_deconvolve_recovers_room_taps_and_flat_band_response(self) -> None:
        sweep, inv = capture.make_sweep(seconds=1.5)
        true_ir = np.zeros(800, dtype=np.float32)
        true_ir[0] = 1.0
        true_ir[120] = 0.35
        true_ir[360] = -0.2
        recorded = np.concatenate([np.zeros(400), np.convolve(sweep, true_ir)])
        recovered = capture.deconvolve_rir(recorded, inv, pre_ms=10.0, length_ms=100.0)
        peak = int(np.argmax(np.abs(recovered)))
        self.assertGreater(recovered[peak], 0.85)
        self.assertAlmostEqual(
            recovered[peak + 120] / recovered[peak], 0.35, delta=0.05
        )
        self.assertAlmostEqual(
            recovered[peak + 360] / recovered[peak], -0.2, delta=0.05
        )
        flat_rec = np.concatenate([np.zeros(200), sweep])
        flat_ir = capture.deconvolve_rir(flat_rec, inv, pre_ms=10.0, length_ms=100.0)
        bands = capture.band_response_db(flat_ir)
        for name, value in bands.items():
            self.assertLess(abs(value), 1.5, (name, value))


class TeammateCaptureHelpersTest(unittest.TestCase):
    def test_slugify_and_audibility_gate_and_prompt_set(self) -> None:
        self.assertEqual(
            capture.slugify_speaker("Sudarshan Nambiar!"), "sudarshan-nambiar"
        )
        self.assertEqual(capture.slugify_speaker("   "), "speaker")
        noise = {"seconds": 2.0, "rms_dbfs": -50.0, "p95_dbfs": -46.3, "peak": 400}
        good = {"seconds": 2.4, "rms_dbfs": -38.0, "p95_dbfs": -31.0, "peak": 2500}
        quiet = {"seconds": 2.4, "rms_dbfs": -49.5, "p95_dbfs": -45.0, "peak": 420}
        short = {"seconds": 0.3, "rms_dbfs": -30.0, "p95_dbfs": -25.0, "peak": 5000}
        self.assertTrue(capture.take_is_audible(good, noise))
        self.assertFalse(capture.take_is_audible(quiet, noise))
        self.assertFalse(capture.take_is_audible(short, noise))
        wakes = [p for p in capture.TEAMMATE_PROMPTS if p[0] == "wake"]
        decoys = [p for p in capture.TEAMMATE_PROMPTS if p[0] == "decoy"]
        self.assertGreaterEqual(len(wakes), 6)
        self.assertGreaterEqual(len(decoys), 4)


if __name__ == "__main__":
    unittest.main()
