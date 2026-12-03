import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from slate.breadboard import PATCH, qemu_build, stale_qemu


def git(checkout: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(checkout), *args], check=True, capture_output=True, text=True
    ).stdout


class StaleQemuTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.checkout = Path(self.directory.name) / "qemu"
        (self.checkout / "hw").mkdir(parents=True)
        git(self.checkout, "init", "-q")
        source = self.checkout / "hw/eth.c"
        source.write_text("int rx;\nint reset = 1;\n")
        git(self.checkout, "add", ".")
        git(
            self.checkout,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-qm",
            "base",
        )
        source.write_text("int rx;\nint reset = 0;\n")
        self.patch = Path(self.directory.name) / "qemu.patch"
        self.patch.write_text(git(self.checkout, "diff"))
        self.binary = self.checkout / "build/qemu-system-xtensa"
        self.binary.parent.mkdir()
        self.binary.write_bytes(b"")

    def tearDown(self):
        self.directory.cleanup()

    def age(self, path: Path, seconds: int) -> None:
        stamp = path.stat().st_mtime - seconds
        os.utime(path, (stamp, stamp))

    def test_a_build_of_the_current_patch_is_accepted(self):
        self.age(self.checkout / "hw/eth.c", 60)
        self.assertIsNone(stale_qemu(self.binary, self.patch))

    def test_a_checkout_without_the_current_patch_is_named(self):
        git(self.checkout, "checkout", "-q", "--", "hw/eth.c")
        problem = stale_qemu(self.binary, self.patch)
        self.assertIn("does not carry the current sim/qemu.patch", problem)
        self.assertIn(str(self.checkout), problem)

    def test_a_binary_older_than_its_patched_sources_is_named(self):
        self.age(self.binary, 60)
        problem = stale_qemu(self.binary, self.patch)
        self.assertIn("older than its patched sources", problem)

    def test_a_binary_outside_a_git_checkout_is_left_alone(self):
        (self.checkout / ".git").rename(self.checkout / "git")
        self.assertIsNone(stale_qemu(self.binary, self.patch))

    def test_each_patch_gets_its_own_qemu_build_folder(self):
        other = Path(self.directory.name) / "other.patch"
        other.write_text(self.patch.read_text() + "\n")
        self.assertEqual(qemu_build(self.patch), qemu_build(self.patch))
        self.assertNotEqual(qemu_build(self.patch), qemu_build(other))
        self.assertEqual(qemu_build(self.patch).name, "qemu-system-xtensa")
        self.assertTrue(qemu_build(PATCH).parent.parent.name.startswith("qemu-slate-"))

    def test_qemu_sh_and_the_harness_agree_on_the_folder(self):
        script = (PATCH.parent.parent / "scripts/qemu.sh").read_text()
        line = next(
            entry for entry in script.splitlines() if entry.startswith("PATCH_ID=")
        )
        command = line.split('"$(', 1)[1].rsplit(')"', 1)[0]
        digest = subprocess.run(
            ["bash", "-c", command.replace('"$ROOT/sim/qemu.patch"', str(PATCH))],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        self.assertEqual(qemu_build(PATCH).parent.parent.name, f"qemu-slate-{digest}")
