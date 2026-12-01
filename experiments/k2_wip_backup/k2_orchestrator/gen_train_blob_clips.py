from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import re
import subprocess
import tempfile
import wave

import numpy as np

ROOT = Path("/home/blob/.blob/worktrees/slate-d853c88d")
VOICES_PATH = ROOT / "firmware/wake/voices.json"
OUT_DIR = ROOT / ".local/sprint3/train-blob-clips"

POS_ISOLATED = [
    ("p0", "Hey Slate."),
    ("p1", "Hey, Slate."),
    ("p2", "Hey Slate!"),
    ("p3", "Hey, Slate,"),
    ("p4", "[whispers] Hey Slate."),
    ("p5", "[tired] Hey, Slate."),
    ("p6", "[excited] Hey Slate!"),
    ("p7", "[sighs] Hey, Slate."),
]

POS_COARTICULATED = [
    ("c0", "Hey Slate, what time is it?"),
    ("c1", "Hey Slate, check my calendar."),
    ("c2", "Hey Slate, set a timer for ten minutes."),
    ("c3", "Hey Slate, how is the weather today?"),
]

HARD_DECOYS = [
    "hey slay",
    "hey sleigh",
    "hey Kate",
    "hey state",
    "hey plate",
    "hey late",
    "hey Nate",
    "hey skate",
    "clean slate",
    "hello slate",
    "slate",
    "today's date",
    "what's the date",
    "stay late",
    "hey eight",
    "hey great",
    "hey Siri",
    "hey Google",
    "Alexa",
    "hey there",
]


def norm_words(text: str) -> list[str]:
    cleaned = re.sub(r"\[[^\]]*\]", " ", text.lower()).replace("8", "eight")
    return re.findall(r"[a-z0-9']+", cleaned)


def load_wav_s16(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").copy()


def save_wav_s16(path: Path, pcm: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm.astype("<i2").tobytes())


def gen_positive(voice: str, tag: str, prompt: str, coarticulated: bool) -> dict | None:
    out_wav = OUT_DIR / "pos" / f"{voice.lower()}_{tag}.wav"
    if out_wav.exists():
        return {"file": str(out_wav), "voice": voice, "tag": tag}
    fallbacks = (
        [prompt]
        if coarticulated
        else [prompt, "Hey, Slate,", "Hey, Slate.", "Hey Slate!"]
    )
    with tempfile.TemporaryDirectory(prefix="slate-tpos-") as tmp:
        tmp_dir = Path(tmp)
        for idx, text in enumerate(fallbacks):
            mp3 = tmp_dir / f"a_{idx}.mp3"
            tr_json = tmp_dir / f"a_{idx}.json"
            raw_wav = tmp_dir / f"a_{idx}.wav"
            subprocess.run(
                ["blob", "media", "speech", text, "--voice", voice, "--out", str(mp3)],
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                ["blob", "media", "transcript", str(mp3), "--out", str(tr_json)],
                check=True,
                capture_output=True,
                text=True,
            )
            tr = json.loads(tr_json.read_text())
            words = tr.get("words") or []
            norm = [norm_words(w.get("text", "")) for w in words]
            match_pair = None
            for wi in range(len(norm) - 1):
                if (
                    norm[wi] == ["hey"]
                    and norm[wi + 1]
                    and norm[wi + 1][0] in {"slate", "slates"}
                ):
                    if not coarticulated and len(norm) > wi + 2:
                        continue
                    if coarticulated and len(norm) < wi + 4:
                        continue
                    match_pair = (words[wi], words[wi + 1])
                    break
            if match_pair is None:
                continue
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    str(mp3),
                    "-ar",
                    "16000",
                    "-ac",
                    "1",
                    "-c:a",
                    "pcm_s16le",
                    "-loglevel",
                    "error",
                    str(raw_wav),
                ],
                check=True,
            )
            pcm = load_wav_s16(raw_wav)
            if coarticulated:
                start_s = max(0.0, float(match_pair[0]["start"]) - 0.12)
                end_s = min(len(pcm) / 16000.0, float(match_pair[1]["end"]) + 0.09)
                s0 = int(round(start_s * 16000))
                s1 = int(round(end_s * 16000))
                if s1 - s0 < 5600:
                    continue
                fade = min(320, len(pcm) - s1)
                sliced = pcm[s0 : s1 + fade].astype(np.float32)
                if fade > 0:
                    sliced[-fade:] *= np.linspace(1.0, 0.0, fade, dtype=np.float32)
                pcm = sliced.astype(np.int16)
            else:
                end_s = min(len(pcm) / 16000.0, float(match_pair[1]["end"]) + 0.12)
                s1 = int(round(end_s * 16000))
                pcm = pcm[: max(s1, 6400)]
            save_wav_s16(out_wav, pcm)
            return {"file": str(out_wav), "voice": voice, "tag": tag}
    return None


def gen_negative(voice: str, d_idx: int, phrase: str) -> dict | None:
    out_wav = OUT_DIR / "neg" / f"{voice.lower()}_d{d_idx:02d}.wav"
    if out_wav.exists():
        return {"file": str(out_wav), "voice": voice, "phrase": phrase}
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    prompts = (
        ["Hey slay.", "Hey, slay!", "Hey slay"]
        if phrase == "hey slay"
        else ["Hey sleigh.", "Hey, sleigh!", "Hey sleigh"]
        if phrase == "hey sleigh"
        else [f"{phrase}.", f"{phrase}!"]
    )
    want = norm_words(phrase)
    with tempfile.TemporaryDirectory(prefix="slate-tneg-") as tmp:
        tmp_dir = Path(tmp)
        for idx, prompt in enumerate(prompts):
            mp3 = tmp_dir / f"n_{idx}.mp3"
            tr_json = tmp_dir / f"n_{idx}.json"
            subprocess.run(
                ["blob", "media", "speech", prompt, "--voice", voice, "--out", str(mp3)],
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                ["blob", "media", "transcript", str(mp3), "--out", str(tr_json)],
                check=True,
                capture_output=True,
                text=True,
            )
            tr = json.loads(tr_json.read_text())
            got = norm_words(str(tr.get("text", "")))
            if not got:
                continue
            bad_pair = any(
                got[k] == "hey" and got[k + 1] in {"slate", "slates"}
                for k in range(len(got) - 1)
            )
            if bad_pair:
                continue
            if phrase in {"slate", "clean slate", "hello slate"}:
                if got != want:
                    continue
            elif "slate" in got or "slates" in got:
                continue
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    str(mp3),
                    "-ar",
                    "16000",
                    "-ac",
                    "1",
                    "-c:a",
                    "pcm_s16le",
                    "-loglevel",
                    "error",
                    str(out_wav),
                ],
                check=True,
            )
            return {"file": str(out_wav), "voice": voice, "phrase": phrase}
    return None


def main() -> None:
    cfg = json.loads(VOICES_PATH.read_text())
    held_out = {v["name"] for v in cfg["held_out_voices"]}
    train_voices = [v["name"] for v in cfg["train_voices"]]
    assert not (held_out & set(train_voices))

    tasks = []
    for v in train_voices:
        for tag, prompt in POS_ISOLATED:
            tasks.append(("pos", v, tag, prompt, False))
        for tag, prompt in POS_COARTICULATED:
            tasks.append(("pos", v, tag, prompt, True))
        for d_idx, phrase in enumerate(HARD_DECOYS):
            tasks.append(("neg", v, d_idx, phrase, False))

    pos_ok = 0
    neg_ok = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = []
        for item in tasks:
            if item[0] == "pos":
                futs.append(
                    pool.submit(gen_positive, item[1], item[2], item[3], item[4])
                )
            else:
                futs.append(pool.submit(gen_negative, item[1], item[2], item[3]))
        for idx, fut in enumerate(as_completed(futs), 1):
            res = fut.result()
            if res is not None:
                if "/pos/" in res["file"]:
                    pos_ok += 1
                else:
                    neg_ok += 1
            if idx % 40 == 0 or idx == len(futs):
                print(
                    f"  [{idx}/{len(futs)}] pos_ok={pos_ok} neg_ok={neg_ok}", flush=True
                )

    (OUT_DIR / "summary.json").write_text(
        json.dumps(
            {
                "train_voices": train_voices,
                "pos_clips": pos_ok,
                "neg_clips": neg_ok,
            },
            indent=2,
        )
        + "\n"
    )
    print(f"DONE: pos_ok={pos_ok} neg_ok={neg_ok}")


if __name__ == "__main__":
    main()
