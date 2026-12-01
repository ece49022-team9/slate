import json
import os
import time
from pathlib import Path

import modal
from slate.voice.audio import SAMPLE_BYTES, SAMPLE_RATE, read_wav
from slate.voice.stt import MODEL, PAUSE_HEADS, REVISION, SpeechToText, app, cache
from slate.voice.stt import image as stt_image

with stt_image.imports():
    import torch
    from huggingface_hub import snapshot_download
    from safetensors import safe_open

PLAIN_MODEL = "kyutai/stt-1b-en_fr"
PLAIN_REVISION = "1c34c6b4f7e9299bb61985f145052ff131005dde"
STEP_SECONDS = 0.08
TRAILING_SECONDS = 2.0


@app.function(
    image=stt_image.add_local_python_source("slate"),
    volumes={"/models": cache},
    timeout=900,
    memory=16384,
)
def compare_checkpoints() -> dict:
    plain = Path(snapshot_download(PLAIN_MODEL, revision=PLAIN_REVISION))
    candle = Path(snapshot_download(MODEL, revision=REVISION))
    cache.commit()
    with (
        safe_open(plain / "model.safetensors", "pt") as old,
        safe_open(candle / "model.safetensors", "pt") as new,
    ):
        old_keys, new_keys = set(old.keys()), set(new.keys())
        shared = sorted(old_keys & new_keys)
        differing = [
            key
            for key in shared
            if not torch.equal(old.get_tensor(key), new.get_tensor(key))
        ]
        extra = sorted(new_keys - old_keys)
        shapes = {
            key: [list(new.get_tensor(key).shape), str(new.get_tensor(key).dtype)]
            for key in extra
        }
    same_files = {
        name: (plain / name).read_bytes() == (candle / name).read_bytes()
        for name in (
            "mimi-pytorch-e351c8d8@125.safetensors",
            "tokenizer_en_fr_audio_8000.model",
        )
    }
    return {
        "shared": len(shared),
        "differing": differing,
        "missing": sorted(old_keys - new_keys),
        "extra": extra,
        "shapes": shapes,
        "same_files": same_files,
    }


async def run_clip(model, pcm: bytes, pauses: bool) -> dict:
    batch = SAMPLE_RATE * SAMPLE_BYTES // 2
    async with modal.Queue.ephemeral() as incoming, modal.Queue.ephemeral() as outgoing:
        call = await model.transcribe.spawn.aio(incoming, outgoing, True, pauses=pauses)
        for offset in range(0, len(pcm), batch):
            await incoming.put.aio(pcm[offset : offset + batch])
        await incoming.put.aio(None)
        timing = await call.get.aio()
        await outgoing.put.aio(None)
        items = []
        while True:
            values = await outgoing.get_many.aio(256)
            items.extend(value for value in values if value is not None)
            if values[-1] is None:
                break
    text = "".join(item for item in items if isinstance(item, str))
    found = [item for item in items if not isinstance(item, str)]
    return {"text": text, "pauses": found, "timing": timing}


@app.local_entrypoint()
async def main(clip: str):
    if os.environ.get("SLATE_APP", "slate") == "slate":
        raise SystemExit(
            "slate.probe: refusing to run against the live slate app; "
            "set SLATE_APP to an experiment app such as slate-turns-exp"
        )
    speech = read_wav(Path(clip).read_bytes())
    pcm = speech + bytes(int(TRAILING_SECONDS * SAMPLE_RATE) * SAMPLE_BYTES)
    speech_end = len(speech) / SAMPLE_BYTES / SAMPLE_RATE
    checkpoints = await compare_checkpoints.remote.aio()
    assert checkpoints["extra"] == [
        f"extra_heads.{index}.weight" for index in range(PAUSE_HEADS)
    ], checkpoints
    assert not checkpoints["missing"] and not checkpoints["differing"], checkpoints
    assert all(checkpoints["same_files"].values()), checkpoints
    model = SpeechToText()
    load_ms = await model.warm.remote.aio()
    plain = await run_clip(model, pcm, pauses=False)
    heads = await run_clip(model, pcm, pauses=True)
    assert heads["text"].strip() and plain["text"] == heads["text"], (
        plain["text"],
        heads["text"],
    )
    assert not plain["pauses"]
    steps = [item["step"] for item in heads["pauses"]]
    assert steps == list(range(steps[0], steps[0] + len(steps))), steps
    for item in heads["pauses"]:
        assert set(item) == {"step", "pause"}, item
        assert len(item["pause"]) == PAUSE_HEADS, item
        assert all(0 <= chance <= 1 for chance in item["pause"]), item
    seconds = {
        item["step"]: (item["step"] + 1) * STEP_SECONDS for item in heads["pauses"]
    }
    during = [
        item["pause"][2]
        for item in heads["pauses"]
        if 1.0 < seconds[item["step"]] < speech_end - 0.3
    ]
    after = [
        item["pause"][2]
        for item in heads["pauses"]
        if seconds[item["step"]] > speech_end + 1.0
    ]
    assert max(after) > 0.6 > min(during), (min(during), max(after))
    per_step = {
        name: round(
            run["timing"]["decode_gpu_ms"] / run["timing"]["cuda_span_count"], 3
        )
        for name, run in (("step", plain), ("step_with_extra_heads", heads))
    }
    print(
        json.dumps(
            {
                "model": f"{MODEL}@{REVISION}",
                "model_load_ms": round(load_ms),
                "checkpoints": checkpoints,
                "text": heads["text"],
                "pause_items": len(steps),
                "first_pause_step": steps[0],
                "head2_min_during_speech": round(min(during), 4),
                "head2_max_after_speech": round(max(after), 4),
                "gpu": heads["timing"]["gpu"],
                "decode_gpu_ms_per_span": per_step,
                "decode_wall_ms": {
                    "step": round(plain["timing"]["decode_ms"], 1),
                    "step_with_extra_heads": round(heads["timing"]["decode_ms"], 1),
                },
                "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            },
            indent=2,
        )
    )
