import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from slate.pio import REINSTALL, build

FAKE = """
import json, sys, time
from pathlib import Path
state = Path(sys.argv[1])
firmware = Path(sys.argv[2])
wanted = sys.argv[3]
fresh = {"runs": [], "framework": "old"}
log = json.loads(state.read_text()) if state.exists() else fresh
defaults = firmware / "sdkconfig.defaults"
stamp = defaults.read_text().split("\\n", 1)[0] if defaults.exists() else None
start = time.monotonic()
time.sleep(float(sys.argv[4]))
if stamp != "# TASMOTA__" + wanted:
    print("*** Reinstall Arduino framework ***")
    log["framework"] = wanted
    defaults.write_text("# TASMOTA__" + wanted + "\\n#\\n")
run = {"framework": log["framework"], "stamp": stamp, "start": start}
run["end"] = time.monotonic()
log["runs"].append(run)
state.write_text(json.dumps(log))
sys.exit(int(sys.argv[5]))
"""


class PioBuildTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        self.fake = root / "fake_pio.py"
        self.fake.write_text(FAKE)
        self.core = root / "core"
        self.tree = root / "tree"
        self.tree.mkdir()

    def tearDown(self):
        self.directory.cleanup()

    def command(self, tree, state, wanted="a", sleep=0.0, code=0):
        return [
            sys.executable,
            str(self.fake),
            str(state),
            str(tree),
            wanted,
            str(sleep),
            str(code),
        ]

    def runs(self, state):
        return json.loads(state.read_text())["runs"]

    def test_a_build_that_rebuilds_the_framework_is_built_again(self):
        state = self.core.parent / "state.json"
        self.assertEqual(build(self.command(self.tree, state), self.tree, self.core), 0)
        self.assertEqual(len(self.runs(state)), 2)
        self.assertEqual(
            (self.core / "slate-framework-settings").read_text(), "# TASMOTA__a\n"
        )

    def test_a_steady_build_runs_once(self):
        state = self.core.parent / "state.json"
        build(self.command(self.tree, state), self.tree, self.core)
        build(self.command(self.tree, state), self.tree, self.core)
        self.assertEqual(len(self.runs(state)), 3)

    def test_a_framework_rebuilt_by_another_tree_is_rebuilt_for_this_one(self):
        other = self.core.parent / "other"
        other.mkdir()
        state = self.core.parent / "state.json"
        build(self.command(self.tree, state, "a"), self.tree, self.core)
        build(self.command(other, state, "b"), other, self.core)
        build(self.command(self.tree, state, "a"), self.tree, self.core)
        last = self.runs(state)[-1]
        self.assertEqual(last["framework"], "a")
        self.assertEqual(
            (self.core / "slate-framework-settings").read_text(), "# TASMOTA__a\n"
        )

    def test_without_the_marker_a_stale_framework_would_be_used(self):
        other = self.core.parent / "other"
        other.mkdir()
        state = self.core.parent / "state.json"
        build(self.command(self.tree, state, "a"), self.tree, self.core)
        build(self.command(other, state, "b"), other, self.core)
        (self.core / "slate-framework-settings").write_text("# TASMOTA__a\n")
        build(self.command(self.tree, state, "a"), self.tree, self.core)
        self.assertEqual(self.runs(state)[-1]["framework"], "b")

    def test_a_failed_build_is_reported_and_not_repeated(self):
        state = self.core.parent / "state.json"
        code = build(self.command(self.tree, state, code=3), self.tree, self.core)
        self.assertEqual(code, 3)
        self.assertEqual(len(self.runs(state)), 1)

    def test_builds_sharing_a_folder_never_overlap(self):
        other = self.core.parent / "other"
        other.mkdir()
        first = self.core.parent / "first.json"
        second = self.core.parent / "second.json"
        threads = [
            threading.Thread(
                target=build,
                args=(self.command(tree, state, sleep=0.3), tree, self.core),
            )
            for tree, state in ((self.tree, first), (other, second))
        ]
        for thread in threads:
            thread.start()
            time.sleep(0.05)
        for thread in threads:
            thread.join()
        spans = sorted(
            (run["start"], run["end"])
            for state in (first, second)
            for run in self.runs(state)
        )
        self.assertEqual(len(spans), 4)
        for (_, end), (start, _) in zip(spans, spans[1:], strict=False):
            self.assertLessEqual(end, start)

    def test_the_reinstall_banner_matches_pioarduino(self):
        builder = Path.home() / ".platformio/platforms/espressif32/builder/frameworks"
        source = builder / "arduino.py"
        if not source.exists():
            self.skipTest("pioarduino's builder is not installed here")
        self.assertIn(REINSTALL, source.read_text())
