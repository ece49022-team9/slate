import os

from slate.board import ROOT

APP = os.getenv("SLATE_APP", "slate")
TTS_APP = f"{APP}-tts"
STT_APP = f"{APP}-stt"
TTS_MODELS = f"{APP}-tts-models"
STT_MODELS = f"{APP}-stt-models"
SETTINGS = ROOT / ".local" / ("cloud.json" if APP == "slate" else f"{APP}.json")
