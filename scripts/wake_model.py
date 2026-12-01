import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODEL = ROOT / "firmware/wake/hey_slate.tflite"
MANIFEST = ROOT / "firmware/wake/hey_slate.json"
OUTPUT = ROOT / "firmware/main/wake_model.cpp"


def render(model: bytes, name: str, cutoff: int, window: int) -> str:
    rows = []
    for at in range(0, len(model), 16):
        rows.append("  " + ", ".join(f"0x{b:02x}" for b in model[at : at + 16]) + ",")
    body = "\n".join(rows)
    return (
        '#include "wake_model.h"\n\n'
        f'const char wake_model_name[] = "{name}";\n'
        f"const size_t wake_model_size = {len(model)};\n"
        f"const uint8_t wake_model_cutoff = {cutoff};\n"
        f"const uint8_t wake_model_window = {window};\n"
        "alignas(16) const uint8_t wake_model_data[] = {\n"
        f"{body}\n"
        "};\n"
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", type=Path, default=MODEL)
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text())
    args.output.write_text(
        render(
            args.model.read_bytes(),
            manifest["name"],
            int(manifest["probability_cutoff"]),
            int(manifest["sliding_window_size"]),
        )
    )
    print(f"slate.wake: wrote {args.output} from {args.model}")


if __name__ == "__main__":
    main()
