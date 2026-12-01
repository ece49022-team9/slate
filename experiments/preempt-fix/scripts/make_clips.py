import json, os, sys, urllib.request, wave
from pathlib import Path
import numpy as np, soxr

OUT = Path(sys.argv[1])
CLIPS = {
    "chart_request": ("coral", "Open the Yahoo Finance chart for ANT and switch it to the five day view."),
    "weather_request": ("verse", "Compare this weekend's weather in West Lafayette and Chicago, day by day, and tell me which city is warmer."),
    "yes": ("coral", "Yes."),
    "yes_casual": ("ash", "Yeah, sure, go ahead."),
    "confirm": ("verse", "Confirm."),
    "no": ("sage", "No, don't."),
    "unclear": ("ash", "Hmm, wait, what was that?"),
    "tv": ("onyx", "And the answer is yes, folks! Stay tuned, we'll be right back after the break."),
}
for name, (voice, text) in CLIPS.items():
    if len(sys.argv) > 2 and name not in sys.argv[2:]:
        continue
    body = {"model": "gpt-4o-mini-tts", "voice": voice, "input": text, "response_format": "pcm",
            "instructions": "Speak naturally, like a person talking to a smart speaker at arm's length." if name != "tv" else "Speak like an excited TV game show host."}
    request = urllib.request.Request("https://api.openai.com/v1/audio/speech", json.dumps(body).encode(),
        {"Authorization": "Bearer " + os.environ["OPENAI_API_KEY"], "content-type": "application/json"})
    pcm = urllib.request.urlopen(request, timeout=60).read()
    samples = np.frombuffer(pcm, dtype="<i2")
    resampled = soxr.resample(samples, 24000, 16000).astype("<i2")
    with wave.open(str(OUT / f"{name}.wav"), "wb") as out:
        out.setnchannels(1); out.setsampwidth(2); out.setframerate(16000); out.writeframes(resampled.tobytes())
    print(name, voice, f"{len(resampled)/16000:.2f}s")
