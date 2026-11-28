import os

from slate.board import ROOT

APP = os.getenv("SLATE_APP", "slate")
TTS_APP = f"{APP}-tts"
STT_APP = f"{APP}-stt"
SETTINGS = ROOT / ".local" / ("cloud.json" if APP == "slate" else f"{APP}.json")
