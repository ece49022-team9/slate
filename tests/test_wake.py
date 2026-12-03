import base64
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
import urllib.request
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st
from slate.wake import (
    EndpointAction,
    Endpointer,
    EndpointSettings,
    EnergyGate,
    EnergyGateSettings,
    EnergyState,
    WakeDetector,
    WakeSettings,
    level_db,
    quantize,
)

ROOT = Path(__file__).resolve().parents[1]
VECTORS = json.loads((ROOT / "tests/vectors/wake_frontend.json").read_text())
FRONTEND_COMMIT = "351c4c69530f5a802da5433581c4863afadf0a00"
FRONTEND_URL = (
    "https://github.com/kahrendt/ESPMicroSpeechFeatures/archive/"
    f"{FRONTEND_COMMIT}.tar.gz"
)
FRONTEND_SOURCE_SHA256 = (
    "23dd578650466add79f2b0aecf054742fa6f196dde07921f81c348ebc34913f6"
)
STATES = {"IDLE": 0, "LISTEN": 1, "MUTE": 2, "TRANSCRIBE": 3, "RESPOND": 4, "ERROR": 5}


def source_digest(directory: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(directory.rglob("*")):
        if path.is_file() and path.suffix in {".c", ".h"}:
            digest.update(path.relative_to(directory).as_posix().encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


def frontend_sources() -> Path:
    cache = (
        Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
        / "slate"
        / f"esp-micro-speech-features-{FRONTEND_COMMIT}"
    )
    if not cache.exists():
        cache.parent.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(FRONTEND_URL, timeout=60) as response:
            archive = response.read()
        staging = Path(tempfile.mkdtemp(prefix="slate-frontend-", dir=cache.parent))
        with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
            for member in bundle.getmembers():
                parts = Path(member.name).parts[1:]
                if (
                    not parts
                    or parts[0] not in {"src", "include"}
                    or not member.isfile()
                ):
                    continue
                target = staging.joinpath(*parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = bundle.extractfile(member)
                assert extracted is not None
                target.write_bytes(extracted.read())
        staging.replace(cache)
    digest = source_digest(cache)
    if digest != FRONTEND_SOURCE_SHA256:
        raise RuntimeError(
            f"slate.test: {cache} sources have sha256 {digest}, expected "
            f"{FRONTEND_SOURCE_SHA256}; delete it and rerun"
        )
    return cache


class Harness:
    def __init__(self) -> None:
        self.directory = tempfile.TemporaryDirectory(prefix="slate-wake-host-")
        work = Path(self.directory.name)
        frontend = frontend_sources()
        cc = os.environ.get("CC") or shutil.which("clang") or shutil.which("gcc")
        cxx = os.environ.get("CXX") or shutil.which("clang++") or shutil.which("g++")
        if cc is None or cxx is None:
            raise RuntimeError(
                "slate.test: no C and C++ compiler; install clang or gcc"
            )
        objects = []
        for source in sorted((frontend / "src").glob("*.c")):
            target = work / f"{source.stem}.o"
            subprocess.run(
                [
                    cc,
                    "-std=c11",
                    "-O1",
                    "-DFIXED_POINT=16",
                    f"-I{frontend / 'include'}",
                    f"-I{frontend / 'src'}",
                    "-c",
                    str(source),
                    "-o",
                    str(target),
                ],
                check=True,
            )
            objects.append(str(target))
        binary = work / "wake"
        subprocess.run(
            [
                cxx,
                "-std=c++17",
                "-O1",
                "-Wall",
                "-DFIXED_POINT=16",
                f"-I{ROOT / 'firmware/main'}",
                f"-I{frontend / 'include'}",
                f"-I{frontend / 'src'}",
                str(ROOT / "tests/firmware_host/wake_harness.cpp"),
                str(ROOT / "firmware/main/wake_logic.cpp"),
                *objects,
                "-o",
                str(binary),
            ],
            check=True,
        )
        self.process = subprocess.Popen(
            [str(binary)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        )

    def run(self, command: str, values: list) -> list[str]:
        assert self.process.stdin is not None and self.process.stdout is not None
        self.process.stdin.write(
            command + " " + " ".join(str(v) for v in values) + "\n"
        )
        self.process.stdin.flush()
        lines = []
        while True:
            line = self.process.stdout.readline()
            if not line:
                raise RuntimeError(f"slate.test: wake harness exited during {command}")
            if line.strip() == "end":
                return lines
            lines.append(line.strip())

    def close(self) -> None:
        if self.process.stdin is not None:
            self.process.stdin.close()
        self.process.wait(timeout=10)
        self.directory.cleanup()


harness: Harness | None = None


def setUpModule() -> None:
    global harness
    harness = Harness()


def tearDownModule() -> None:
    if harness is not None:
        harness.close()


def device() -> Harness:
    assert harness is not None
    return harness


def device_detector(
    config: WakeSettings, steps: list[tuple[bool, int]]
) -> list[tuple[int, int]]:
    values = [config.cutoff, config.window, config.warmup, len(steps)]
    for inferred, probability in steps:
        values += [int(inferred), probability]
    return [
        tuple(int(x) for x in line.split()) for line in device().run("detector", values)
    ]


def python_detector(
    config: WakeSettings, steps: list[tuple[bool, int]]
) -> list[tuple[int, int]]:
    detector = WakeDetector(config)
    out = []
    for inferred, probability in steps:
        heard = detector.step(inferred, probability)
        out.append((int(heard), detector.average()))
    return out


def device_endpoint(
    config: EndpointSettings, noise: float, levels: list[float]
) -> list[int]:
    values = [
        config.margin_db,
        config.floor_db,
        config.grace_frames,
        config.speech_frames,
        config.silence_frames,
        config.start_frames,
        config.max_frames,
        noise,
        len(levels),
        *levels,
    ]
    return [int(line) for line in device().run("endpoint", values)]


def python_endpoint(
    config: EndpointSettings, noise: float, levels: list[float]
) -> list[int]:
    endpointer = Endpointer(config)
    endpointer.start(noise)
    return [endpointer.step(level).value for level in levels]


def strided(probabilities: list[int], stride: int = 3) -> list[tuple[bool, int]]:
    steps = []
    for probability in probabilities:
        steps += [(False, 0)] * (stride - 1) + [(True, probability)]
    return steps


quarter_db = st.integers(-480, 0).map(lambda q: q / 4)
detector_settings = st.builds(
    WakeSettings,
    cutoff=st.integers(1, 254),
    window=st.integers(1, 16),
    warmup=st.integers(0, 120),
)
endpoint_settings = st.builds(
    EndpointSettings,
    margin_db=st.integers(0, 80).map(lambda q: q / 4),
    floor_db=st.integers(-320, -80).map(lambda q: q / 4),
    grace_frames=st.integers(0, 40),
    speech_frames=st.integers(1, 40),
    silence_frames=st.integers(1, 120),
    start_frames=st.integers(1, 300),
    max_frames=st.integers(1, 400),
)


class FrontendTest(unittest.TestCase):
    def test_device_features_match_the_training_features(self) -> None:
        for case in VECTORS["cases"]:
            samples = list(memoryview(base64.b64decode(case["samples"])).cast("h"))
            lines = device().run("features", [len(samples), *samples])
            features = [[int(v) for v in line.split()] for line in lines]
            expected = case["features"]
            self.assertEqual(len(features), len(expected), case["name"])
            diffs = 0
            for row, want in zip(features, expected, strict=True):
                self.assertEqual(len(row), len(want), case["name"])
                for got_val, want_val in zip(row, want, strict=True):
                    self.assertLessEqual(abs(got_val - want_val), 1, case["name"])
                    diffs += got_val != want_val
            self.assertLessEqual(diffs, 2, case["name"])

    def test_quantize_matches_the_model_input_scale(self) -> None:
        values = list(range(0, 1100))
        lines = device().run("quantize", [len(values), *values])
        self.assertEqual([int(v) for v in lines], [quantize(v) for v in values])
        for value in values:
            real = value * 0.0390625
            expected = max(-128, min(127, round(real / (26.0 / 256)) - 128))
            self.assertLessEqual(abs(quantize(value) - expected), 1, value)


class DetectorTest(unittest.TestCase):
    @settings(max_examples=300, deadline=None)
    @given(
        detector_settings,
        st.lists(st.tuples(st.booleans(), st.integers(0, 255)), max_size=400),
    )
    def test_device_and_evaluation_detectors_agree(self, config, steps) -> None:
        self.assertEqual(device_detector(config, steps), python_detector(config, steps))

    @settings(max_examples=200, deadline=None)
    @given(detector_settings, st.lists(st.integers(0, 255), max_size=200))
    def test_no_detection_during_warmup_or_right_after_a_detection(
        self, config, probs
    ) -> None:
        heard = [
            i for i, (h, _) in enumerate(device_detector(config, strided(probs))) if h
        ]
        if heard:
            self.assertGreaterEqual(heard[0], config.warmup)
        for first, second in zip(heard, heard[1:], strict=False):
            self.assertGreater(second - first, config.warmup)

    def test_sustained_confidence_after_warmup_detects_once(self) -> None:
        config = WakeSettings(cutoff=247, window=5, warmup=100)
        steps = strided([0] * 40 + [255] * 8 + [0] * 40)
        heard = [i for i, (h, _) in enumerate(device_detector(config, steps)) if h]
        self.assertEqual(len(heard), 1)

    def test_a_single_confident_inference_is_not_enough(self) -> None:
        config = WakeSettings(cutoff=247, window=5, warmup=0)
        steps = strided([0] * 10 + [255] + [0] * 10)
        self.assertFalse(any(h for h, _ in device_detector(config, steps)))

    def test_probability_at_the_cutoff_never_detects(self) -> None:
        config = WakeSettings(cutoff=200, window=4, warmup=0)
        steps = strided([200] * 60)
        self.assertFalse(any(h for h, _ in device_detector(config, steps)))


class EndpointTest(unittest.TestCase):
    @settings(max_examples=300, deadline=None)
    @given(endpoint_settings, quarter_db, st.lists(quarter_db, max_size=500))
    def test_device_and_evaluation_endpointers_agree(
        self, config, noise, levels
    ) -> None:
        self.assertEqual(
            device_endpoint(config, noise, levels),
            python_endpoint(config, noise, levels),
        )

    @settings(max_examples=200, deadline=None)
    @given(endpoint_settings, quarter_db, st.lists(quarter_db, max_size=500))
    def test_a_request_always_ends_once_and_by_the_limit(
        self, config, noise, levels
    ) -> None:
        actions = python_endpoint(config, noise, levels)
        ends = [i for i, a in enumerate(actions) if a != EndpointAction.WAIT.value]
        self.assertLessEqual(len(ends), 1)
        if len(levels) >= config.max_frames:
            self.assertEqual(len(ends), 1)
            self.assertLess(ends[0], config.max_frames)

    @settings(max_examples=200, deadline=None)
    @given(endpoint_settings, quarter_db, st.lists(quarter_db, max_size=500))
    def test_finish_before_the_limit_needs_speech_then_silence(
        self, config, noise, levels
    ) -> None:
        actions = python_endpoint(config, noise, levels)
        threshold = max(noise + config.margin_db, config.floor_db)
        for i, action in enumerate(actions):
            if action == EndpointAction.FINISH.value and i + 1 < config.max_frames:
                counted = levels[config.grace_frames : i + 1]
                self.assertGreaterEqual(
                    sum(1 for v in counted if v >= threshold), config.speech_frames
                )
                tail = levels[i + 1 - config.silence_frames : i + 1]
                self.assertTrue(all(v < threshold for v in tail))
            if action == EndpointAction.ABANDON.value:
                counted = levels[config.grace_frames : i + 1]
                self.assertLess(
                    sum(1 for v in counted if v >= threshold), config.speech_frames
                )

    def test_wake_then_request_then_pause_finishes(self) -> None:
        config = EndpointSettings()
        levels = [-30.0] * 20 + [-65.0] * 30 + [-30.0] * 150 + [-65.0] * 120
        actions = device_endpoint(config, -70.0, levels)
        self.assertIn(EndpointAction.FINISH.value, actions)
        self.assertEqual(actions.index(EndpointAction.FINISH.value), 200 + 90 - 1)

    def test_wake_word_alone_abandons_after_six_seconds(self) -> None:
        config = EndpointSettings()
        actions = device_endpoint(config, -70.0, [-30.0] * 15 + [-66.0] * 700)
        self.assertEqual(actions.index(EndpointAction.ABANDON.value), 599)

    def test_a_short_pause_inside_the_request_does_not_end_it(self) -> None:
        config = EndpointSettings()
        levels = (
            [-65.0] * 30 + [-30.0] * 60 + [-65.0] * 60 + [-30.0] * 60 + [-65.0] * 89
        )
        actions = device_endpoint(config, -70.0, levels)
        self.assertTrue(all(a == EndpointAction.WAIT.value for a in actions))


class GateTest(unittest.TestCase):
    def test_wake_word_needs_the_turn_machine_and_a_quiet_speaker(self) -> None:
        rows = [
            (turn_armed, speaking, live)
            for turn_armed in (0, 1)
            for speaking in (0, 1)
            for live in (0, 1)
        ]
        values = [len(rows)] + [v for row in rows for v in row]
        lines = device().run("gate", values)
        for row, line in zip(rows, lines, strict=True):
            turn_armed, speaking, live = row
            expected = turn_armed == 1 and not speaking and not live
            self.assertEqual(line == "1", expected, row)


class RearmTest(unittest.TestCase):
    def test_second_hey_slate_right_after_a_turn_is_heard_without_a_new_warmup(
        self,
    ) -> None:
        config = WakeSettings(cutoff=200, window=4, warmup=100)
        warm = [(True, 10)] * 100
        first = [(True, 250)] * 4
        disarmed = [(2, 0)] * 300
        second = [(True, 250)] * 4
        lines = device_detector(config, warm + first + disarmed + second)
        heard = [i for i, (h, _) in enumerate(lines) if h]
        self.assertEqual(len(heard), 2, heard)
        self.assertLess(heard[1] - (len(warm) + len(first) + len(disarmed)), 4)

    def test_old_rearm_reset_needed_a_full_second_of_warmup(self) -> None:
        detector = WakeDetector(WakeSettings(cutoff=200, window=4, warmup=100))
        for _ in range(100):
            detector.step(True, 10)
        detector.reset()
        heard = [detector.step(True, 250) for _ in range(4)]
        self.assertFalse(any(heard))

    def test_python_twin_clears_the_window_like_the_device(self) -> None:
        config = WakeSettings(cutoff=200, window=4, warmup=10)
        steps = [(True, 10)] * 10 + [(True, 240)] * 2 + [(2, 0)] + [(True, 240)] * 2
        detector = WakeDetector(config)
        expected = []
        for inferred, probability in steps:
            if inferred == 2:
                detector.clear_window()
                expected.append((0, detector.average()))
            else:
                heard = detector.step(inferred, probability)
                expected.append((int(heard), detector.average()))
        self.assertEqual(device_detector(config, steps), expected)


class LevelTest(unittest.TestCase):
    @settings(max_examples=100, deadline=None)
    @given(st.lists(st.integers(-32768, 32767), min_size=1, max_size=320))
    def test_device_level_matches_evaluation(self, samples) -> None:
        device_level = float(device().run("level", [len(samples), *samples])[0])
        self.assertAlmostEqual(device_level, level_db(samples), places=2)

    def test_noise_floor_settles_on_the_quiet_level_and_ignores_speech_bursts(
        self,
    ) -> None:
        levels = [-62.0] * 300 + [-25.0] * 50 + [-62.0] * 50
        lines = device().run("floor", [len(levels), *levels])
        floors = [float(v) for v in lines]
        self.assertAlmostEqual(floors[299], -62.0, places=2)
        self.assertLess(max(floors[300:350]), -58.0)
        self.assertTrue(all(-62.01 <= f <= -25.0 for f in floors))


energy_settings = st.builds(
    EnergyGateSettings,
    margin_db=st.integers(0, 60).map(lambda q: q / 4),
    floor_db=st.integers(-320, -120).map(lambda q: q / 4),
    hangover_frames=st.integers(0, 60),
    warmup_frames=st.integers(0, 40),
)


class EnergyGateTest(unittest.TestCase):
    @settings(max_examples=200, deadline=None)
    @given(
        energy_settings,
        st.lists(st.tuples(quarter_db, quarter_db), max_size=200),
    )
    def test_device_and_python_energy_gates_agree(self, config, pairs) -> None:
        values = [
            config.margin_db,
            config.floor_db,
            config.hangover_frames,
            config.warmup_frames,
            len(pairs),
        ]
        for level, noise in pairs:
            values += [level, noise]
        device_states = [int(line) for line in device().run("energy", values)]
        gate = EnergyGate(config)
        python_states = [gate.step(level, noise).value for level, noise in pairs]
        self.assertEqual(device_states, python_states)

    def test_sleeps_when_quiet_wakes_once_and_holds_hangover(self) -> None:
        config = EnergyGateSettings(
            margin_db=5.0, floor_db=-64.0, hangover_frames=10, warmup_frames=5
        )
        gate = EnergyGate(config)
        warmup = [gate.step(-55.0, -50.0) for _ in range(5)]
        self.assertTrue(all(s == EnergyState.ACTIVE for s in warmup))
        self.assertEqual(gate.step(-55.0, -50.0), EnergyState.QUIET)
        self.assertEqual(gate.step(-55.0, -50.0), EnergyState.QUIET)
        self.assertEqual(gate.step(-40.0, -50.0), EnergyState.WAKE)
        self.assertEqual(gate.step(-40.0, -50.0), EnergyState.ACTIVE)
        tail = [gate.step(-55.0, -50.0) for _ in range(10)]
        self.assertTrue(all(s == EnergyState.ACTIVE for s in tail))
        self.assertEqual(gate.step(-55.0, -50.0), EnergyState.QUIET)


class ModelGeneratorTest(unittest.TestCase):
    def test_render_embeds_bytes_and_manifest_parameters(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "wake_model", ROOT / "scripts/wake_model.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        rendered = module.render(bytes([0, 1, 255, 16]), "hey slate", 242, 5)
        self.assertIn('const char wake_model_name[] = "hey slate";', rendered)
        self.assertIn("const size_t wake_model_size = 4;", rendered)
        self.assertIn("const uint8_t wake_model_cutoff = 242;", rendered)
        self.assertIn("const uint8_t wake_model_window = 5;", rendered)
        self.assertIn("0x00, 0x01, 0xff, 0x10,", rendered)

    def test_committed_model_matches_manifest_and_firmware_array(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "wake_model", ROOT / "scripts/wake_model.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        model_bytes = (ROOT / "firmware/wake/hey_slate.tflite").read_bytes()
        self.assertEqual(model_bytes[4:8], b"TFL3")
        manifest = json.loads((ROOT / "firmware/wake/hey_slate.json").read_text())
        expected = module.render(
            model_bytes,
            manifest["name"],
            int(manifest["probability_cutoff"]),
            int(manifest["sliding_window_size"]),
        )
        actual = (ROOT / "firmware/main/wake_model.cpp").read_text()
        self.assertEqual(actual, expected)


class MicGateSourceTest(unittest.TestCase):
    def test_wake_opens_the_mic_only_through_the_turn_machine(self) -> None:
        wake_src = (ROOT / "firmware/main/wake.cpp").read_text()
        self.assertIn("slate_event(TurnEvent::WAKE)", wake_src)
        self.assertIn("slate_wake_armed()", wake_src)
        self.assertNotIn("slate_request_state", wake_src)
        self.assertNotIn("cloud_audio", wake_src)
        device_cmd = (ROOT / "firmware/main/device_command.cpp").read_text()
        self.assertNotIn("wake_", device_cmd)
        cloud = (ROOT / "firmware/main/cloud.cpp").read_text()
        self.assertNotIn("wake_", cloud)
        pio = (ROOT / "firmware/platformio.ini").read_text()
        tft_section = pio.split("[env:slate-s3-voice-test-tft]")[1].split("[env:")[0]
        oled_section = pio.split("[env:slate-s3-voice-test]")[1].split("[env:")[0]
        self.assertIn("-DSLATE_WAKE", tft_section)
        self.assertNotIn("-DSLATE_WAKE", oled_section)


if __name__ == "__main__":
    unittest.main()
