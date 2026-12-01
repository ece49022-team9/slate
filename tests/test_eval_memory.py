import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from slate.evaluation import runner
from slate.memory.drive import MemoryDrive


class EvalMemoryArmTests(unittest.TestCase):
    def test_profile_config_installs_slate_memory_for_arm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            fake_home.mkdir()
            (fake_home / "auth.json").write_text("{}", encoding="utf-8")
            profile = Path(tmp) / "profile"
            with patch.object(runner, "PROFILE", fake_home):
                runner.profile_config(
                    profile,
                    "slate-memory",
                    "gpt-6.1-sol",
                    "openai-codex",
                    8645,
                )
            cfg = json.loads((profile / "config.yaml").read_text(encoding="utf-8"))
            self.assertEqual(cfg["memory"]["provider"], "slate-memory")
            self.assertEqual(cfg["platform_toolsets"]["api_server"], ["memory"])
            self.assertTrue((profile / "plugins/slate-memory/__init__.py").is_file())

    def test_ingest_slate_memory_populates_drive_without_gold_answers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "profile"
            profile.mkdir()
            history = {
                "haystack_dates": [
                    "2026/11/10 (Tue) 10:00",
                    "2026/11/12 (Thu) 14:30",
                ],
                "haystack_sessions": [
                    [
                        {"role": "user", "content": "I prefer oat milk in my coffee."},
                        {"role": "assistant", "content": "Noted, oat milk."},
                    ],
                    [
                        {"role": "user", "content": "My bike lock code is 4821."},
                        {"role": "assistant", "content": "Got it."},
                    ],
                ],
            }
            stats = runner.ingest_slate_memory(profile, history, use_llm=False)
            self.assertGreaterEqual(stats["note_count"], 1)
            self.assertGreaterEqual(stats["entry_count"], 2)
            drive = MemoryDrive(profile / "slate-memory")
            self.assertTrue(drive.search("4821", record_usage=False))
            self.assertTrue(drive.search("oat milk", record_usage=False))
            ok, issues = drive.verify_index_integrity()
            self.assertTrue(ok, issues)


if __name__ == "__main__":
    unittest.main()
