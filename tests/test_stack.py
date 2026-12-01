import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROBE = """
import json
from unittest.mock import patch
import modal
from slate import stack
from slate.voice import client, stt, tts

with patch.object(modal.Cls, "from_name") as resolve:
    client.speech_backends()
print(json.dumps({
    "stt_app": stt.app.name,
    "tts_app": tts.app.name,
    "stt_models": stt.cache.name,
    "tts_models": tts.cache.name,
    "client_stt": [call.args for call in resolve.call_args_list],
    "settings": stack.SETTINGS.name,
}))
"""


def names(app: str | None) -> dict:
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("SLATE_APP", "SLATE_STT", "SLATE_TTS")
    }
    if app is not None:
        env["SLATE_APP"] = app
    env["PYTHONPATH"] = str(ROOT / "server")
    result = subprocess.run(
        [sys.executable, "-c", PROBE],
        env=env,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


class SpeechAppIsolationTests(unittest.TestCase):
    def test_the_live_app_keeps_its_speech_app_and_volume_names(self):
        for app in (None, "slate"):
            with self.subTest(app=app):
                self.assertEqual(
                    names(app),
                    {
                        "stt_app": "slate-stt",
                        "tts_app": "slate-tts",
                        "stt_models": "slate-stt-models",
                        "tts_models": "slate-tts-models",
                        "client_stt": [["slate-stt", "SpeechToText"]],
                        "settings": "cloud.json",
                    },
                )

    def test_an_experiment_app_gets_its_own_speech_apps_and_volumes(self):
        seen = names("slate-turns-exp")
        self.assertEqual(
            seen,
            {
                "stt_app": "slate-turns-exp-stt",
                "tts_app": "slate-turns-exp-tts",
                "stt_models": "slate-turns-exp-stt-models",
                "tts_models": "slate-turns-exp-tts-models",
                "client_stt": [["slate-turns-exp-stt", "SpeechToText"]],
                "settings": "slate-turns-exp.json",
            },
        )
        live = names(None)
        for key in ("stt_app", "tts_app", "stt_models", "tts_models"):
            self.assertNotEqual(seen[key], live[key])

    def test_the_cloud_image_and_the_makefile_pass_the_app_name_down(self):
        cloud = (ROOT / "server/slate/cloud.py").read_text()
        self.assertIn('"SLATE_APP": APP,', cloud)
        makefile = (ROOT / "Makefile").read_text()
        modal_line = next(
            line for line in makefile.splitlines() if line.startswith("MODAL :=")
        )
        self.assertIn("SLATE_APP=$(APP)", modal_line)
        deploy = makefile.split("voice-deploy:", 1)[1].split("\n\n", 1)[0]
        self.assertEqual(deploy.count("$(MODAL)"), 2)
        self.assertIn("slate.voice.stt", deploy)
        self.assertIn("slate.voice.tts", deploy)


if __name__ == "__main__":
    unittest.main()
