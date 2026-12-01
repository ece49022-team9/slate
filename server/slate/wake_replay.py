import base64
import hashlib
import io
import json
import math
import os
import re
import shlex
import shutil
import struct
import subprocess
import tarfile
import tempfile
import threading
import urllib.request
import wave
import zlib
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
FEATURES = 40
HOP_SAMPLES = 160
BOARD_ARENA_LIMIT = 40960
BATCH_HOPS = 128

WAKE_TRACE_VALID = 1 << 0
WAKE_TRACE_INFERRED = 1 << 1
WAKE_TRACE_HEARD = 1 << 2
WAKE_TRACE_ARMED = 1 << 3
WAKE_TRACE_PCM = 1 << 4
WAKE_TRACE_SPEAKING = 1 << 5

FRONTEND_COMMIT = "351c4c69530f5a802da5433581c4863afadf0a00"
FRONTEND_URL = (
    "https://github.com/kahrendt/ESPMicroSpeechFeatures/archive/"
    f"{FRONTEND_COMMIT}.tar.gz"
)
FRONTEND_SOURCE_SHA256 = (
    "23dd578650466add79f2b0aecf054742fa6f196dde07921f81c348ebc34913f6"
)

TFLM_COMMIT = "75e189e376132a2dcc572995d1b73b5dae6229ec"
TFLM_URL = f"https://github.com/espressif/esp-tflite-micro/archive/{TFLM_COMMIT}.tar.gz"
TFLM_ARCHIVE_SHA256 = "38bb8ce233ad45dc5a1ae7d2c3c2759e678c0ae29600bbfb610ddde4bb3def74"

BEGIN_RE = re.compile(
    r"^slate\.wake\.trace\.begin: epoch=(\d+) model_crc=([0-9a-fA-F]{8}) "
    r"model_size=(\d+) stride=(\d+) cutoff=(\d+) window=(\d+) warmup=(\d+) pcm=(\d+)$"
)
HOP_RE = re.compile(
    r"^slate\.wake\.trace: epoch=(\d+) seq=(\d+) flags=(\d+) step=(\d+) "
    r"prob=(\d+) avg=(\d+) crc=([0-9a-fA-F]{8}) feat=([A-Za-z0-9+/=-]+)"
    r"(?: pcm=([A-Za-z0-9+/=]+))?$"
)
END_RE = re.compile(r"^slate\.wake\.trace\.end: epoch=(\d+) hops=(\d+) dropped=(\d+)$")
PERF_RE = re.compile(
    r"^slate\.wake\.perf: inferences=(\d+) infer_us=(\d+)/(\d+) "
    r"frontend_us=(\d+)/(\d+) cpu=([0-9.]+)% skipped=(\d+) floor_db=([-0-9.]+) "
    r"dropped=(\d+) stack=(\d+) psram_free=(\d+) internal_free=(\d+)$"
)


def _cache_root() -> Path:
    base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "slate"
    base.mkdir(parents=True, exist_ok=True)
    return base


def _source_digest(directory: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(directory.rglob("*")):
        if path.is_file() and path.suffix in {".c", ".h"}:
            digest.update(path.relative_to(directory).as_posix().encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


def _safe_parts(member_name: str, allowed_roots: set[str]) -> tuple[str, ...] | None:
    parts = Path(member_name).parts[1:]
    if not parts or parts[0] not in allowed_roots:
        return None
    if any(p in {"..", ".", ""} for p in parts):
        return None
    return parts


def ensure_frontend_sources() -> Path:
    cache = _cache_root() / f"esp-micro-speech-features-{FRONTEND_COMMIT}"
    if cache.exists() and _source_digest(cache) != FRONTEND_SOURCE_SHA256:
        shutil.rmtree(cache, ignore_errors=True)
    if not cache.exists():
        with urllib.request.urlopen(FRONTEND_URL, timeout=60) as response:
            archive = response.read()
        staging = Path(tempfile.mkdtemp(prefix="slate-fe-", dir=cache.parent))
        try:
            with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
                for member in bundle.getmembers():
                    if not member.isfile():
                        continue
                    parts = _safe_parts(member.name, {"src", "include"})
                    if parts is None:
                        continue
                    target = staging.joinpath(*parts)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    extracted = bundle.extractfile(member)
                    assert extracted is not None
                    target.write_bytes(extracted.read())
            if _source_digest(staging) != FRONTEND_SOURCE_SHA256:
                raise RuntimeError("slate.wake.replay: frontend source sha256 mismatch")
            try:
                staging.replace(cache)
            except OSError:
                shutil.rmtree(staging, ignore_errors=True)
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
    digest = _source_digest(cache)
    if digest != FRONTEND_SOURCE_SHA256:
        raise RuntimeError(
            f"slate.wake.replay: {cache} sha256 {digest} != {FRONTEND_SOURCE_SHA256}"
        )
    return cache


def ensure_tflm_sources() -> Path:
    local = ROOT / "firmware/managed_components/espressif__esp-tflite-micro"
    if (local / "tensorflow/lite/micro/micro_interpreter.cc").exists():
        return local
    cache = _cache_root() / f"esp-tflite-micro-{TFLM_COMMIT}"
    if (cache / "tensorflow/lite/micro/micro_interpreter.cc").exists():
        return cache
    with urllib.request.urlopen(TFLM_URL, timeout=120) as response:
        archive = response.read()
    digest = hashlib.sha256(archive).hexdigest()
    if digest != TFLM_ARCHIVE_SHA256:
        raise RuntimeError(
            f"slate.wake.replay: tflm archive sha256 {digest} != {TFLM_ARCHIVE_SHA256}"
        )
    staging = Path(tempfile.mkdtemp(prefix="slate-tflm-", dir=cache.parent))
    try:
        with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
            for member in bundle.getmembers():
                if not member.isfile():
                    continue
                parts = _safe_parts(
                    member.name, {"tensorflow", "third_party", "signal"}
                )
                if parts is None:
                    continue
                target = staging.joinpath(*parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = bundle.extractfile(member)
                assert extracted is not None
                target.write_bytes(extracted.read())
        try:
            staging.replace(cache)
        except OSError:
            shutil.rmtree(staging, ignore_errors=True)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    return cache


def _resolve_compiler(env_key: str, fallbacks: tuple[str, ...]) -> list[str]:
    override = os.environ.get(env_key)
    if override:
        parts = shlex.split(override)
        if parts:
            return parts
    for candidate in fallbacks:
        found = shutil.which(candidate)
        if found:
            return [found]
    raise RuntimeError(f"slate.wake.replay: no compiler found for {env_key}")


def build_replay_binary() -> Path:
    frontend = ensure_frontend_sources()
    tflm = ensure_tflm_sources()
    host_src = ROOT / "tests/firmware_host/wake_replay_host.cpp"
    logic_src = ROOT / "firmware/main/wake_logic.cpp"
    logic_hdr = ROOT / "firmware/main/wake_logic.h"

    cc_cmd = _resolve_compiler("CC", ("clang", "gcc"))
    cxx_cmd = _resolve_compiler("CXX", ("clang++", "g++"))

    key_hash = hashlib.sha256()
    for p in (host_src, logic_src, logic_hdr):
        key_hash.update(p.read_bytes())
    key_hash.update(FRONTEND_COMMIT.encode())
    key_hash.update(TFLM_COMMIT.encode())
    key_hash.update(str(tflm).encode())
    key_hash.update(" ".join(cc_cmd).encode())
    key_hash.update(" ".join(cxx_cmd).encode())
    key_hash.update(b"-ffp-contract=off-v2")
    key_hash.update(os.uname().sysname.encode())
    key_hash.update(os.uname().machine.encode())
    digest = key_hash.hexdigest()[:16]

    bin_dir = _cache_root() / f"wake-replay-host-{digest}"
    binary = bin_dir / "wake_replay_host"
    if binary.exists():
        return binary

    staging = Path(tempfile.mkdtemp(prefix="slate-replay-build-", dir=_cache_root()))
    try:
        includes = [
            f"-I{tflm}",
            f"-I{tflm / 'third_party/flatbuffers/include'}",
            f"-I{tflm / 'third_party/gemmlowp'}",
            f"-I{tflm / 'third_party/ruy'}",
            f"-I{tflm / 'third_party/kissfft'}",
            f"-I{frontend / 'include'}",
            f"-I{frontend / 'src'}",
            f"-I{ROOT / 'firmware/main'}",
        ]

        c_sources = sorted((frontend / "src").glob("*.c"))
        tflm_sources = [
            *(tflm / "tensorflow/lite/micro").glob("*.cc"),
            *(tflm / "tensorflow/lite/micro/tflite_bridge").glob("*.cc"),
            *(tflm / "tensorflow/lite/micro/memory_planner").glob("*.cc"),
            *(tflm / "tensorflow/lite/micro/arena_allocator").glob("*.cc"),
            tflm / "tensorflow/lite/kernels/kernel_util.cc",
            tflm / "tensorflow/lite/core/c/common.cc",
            tflm / "tensorflow/lite/core/api/flatbuffer_conversions.cc",
            tflm / "tensorflow/lite/core/api/tensor_utils.cc",
            tflm / "tensorflow/lite/kernels/internal/common.cc",
            tflm / "tensorflow/lite/kernels/internal/quantization_util.cc",
            tflm / "tensorflow/lite/kernels/internal/portable_tensor_utils.cc",
            tflm / "tensorflow/lite/kernels/internal/tensor_utils.cc",
            tflm / "tensorflow/lite/kernels/internal/tensor_ctypes.cc",
            tflm
            / "tensorflow/lite/kernels/internal/reference/portable_tensor_utils.cc",
            tflm / "tensorflow/compiler/mlir/lite/core/api/error_reporter.cc",
            tflm / "tensorflow/compiler/mlir/lite/schema/schema_utils.cc",
        ]
        kernels = [
            "activations",
            "activations_common",
            "add",
            "add_common",
            "assign_variable",
            "call_once",
            "concatenation",
            "conv",
            "conv_common",
            "depthwise_conv",
            "depthwise_conv_common",
            "fully_connected",
            "fully_connected_common",
            "kernel_util",
            "logistic",
            "logistic_common",
            "mul",
            "mul_common",
            "pack",
            "pad",
            "pad_common",
            "pooling",
            "pooling_common",
            "quantize",
            "quantize_common",
            "read_variable",
            "reduce",
            "reduce_common",
            "reshape",
            "reshape_common",
            "split_v",
            "strided_slice",
            "strided_slice_common",
            "var_handle",
        ]
        for k in kernels:
            kp = tflm / "tensorflow/lite/micro/kernels" / f"{k}.cc"
            if kp.exists():
                tflm_sources.append(kp)

        cxx_sources = [
            src
            for src in tflm_sources
            if "test" not in src.stem
            and src.stem not in {"mock_micro_graph", "fake_micro_context"}
        ] + [logic_src, host_src]

        jobs: list[tuple[list[str], Path]] = []
        for idx, src in enumerate(c_sources):
            obj = staging / f"fe_{idx}_{src.stem}.o"
            cmd = [
                *cc_cmd,
                "-std=c11",
                "-O2",
                "-ffp-contract=off",
                "-DFIXED_POINT=16",
                *includes,
                "-c",
                str(src),
                "-o",
                str(obj),
            ]
            jobs.append((cmd, obj))

        cxx_flags = [
            *cxx_cmd,
            "-std=c++17",
            "-O2",
            "-ffp-contract=off",
            "-fno-exceptions",
            "-fno-rtti",
            "-DTF_LITE_STATIC_MEMORY",
            "-DTF_LITE_DISABLE_X86_NEON",
            *includes,
        ]
        for idx, src in enumerate(cxx_sources):
            obj = staging / f"cxx_{idx}_{src.stem}.o"
            jobs.append(([*cxx_flags, "-c", str(src), "-o", str(obj)], obj))

        def compile_one(item: tuple[list[str], Path]) -> str:
            cmd, obj = item
            subprocess.run(cmd, check=True)
            return str(obj)

        with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as pool:
            objects = list(pool.map(compile_one, jobs))

        staged_bin = staging / "wake_replay_host"
        subprocess.run([*cxx_flags, *objects, "-lm", "-o", str(staged_bin)], check=True)
        for obj_path in staging.glob("*.o"):
            obj_path.unlink(missing_ok=True)
        try:
            staging.replace(bin_dir)
        except OSError:
            shutil.rmtree(staging, ignore_errors=True)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    if not binary.exists():
        raise RuntimeError("slate.wake.replay: failed to stage replay host binary")
    return binary


@dataclass
class TraceHopRecord:
    timestamp: float
    epoch: int
    seq: int
    flags: int
    step: int
    prob: int
    avg: int
    crc: int
    features: list[int] | None
    pcm: list[int] | None

    @property
    def valid(self) -> bool:
        return bool(self.flags & WAKE_TRACE_VALID)

    @property
    def inferred(self) -> bool:
        return bool(self.flags & WAKE_TRACE_INFERRED)

    @property
    def heard(self) -> bool:
        return bool(self.flags & WAKE_TRACE_HEARD)

    @property
    def armed(self) -> bool:
        return bool(self.flags & WAKE_TRACE_ARMED)

    @property
    def has_pcm(self) -> bool:
        return bool(self.flags & WAKE_TRACE_PCM)

    @property
    def speaking(self) -> bool:
        return bool(self.flags & WAKE_TRACE_SPEAKING)


@dataclass
class TraceEpoch:
    epoch: int
    model_crc: int = 0
    model_size: int = 0
    stride: int = 0
    cutoff: int = 242
    window: int = 4
    warmup: int = 100
    pcm: bool = False
    anchored: bool = False
    ended: bool = False
    reported_hops: int | None = None
    reported_dropped: int = 0
    seq_gaps: int = 0
    crc_errors: int = 0
    hops: list[TraceHopRecord] = field(default_factory=list)


@dataclass
class TraceSession:
    epochs: list[TraceEpoch] = field(default_factory=list)
    malformed_lines: int = 0
    perf_records: list[dict] = field(default_factory=list)
    trials: list[dict] = field(default_factory=list)


def compute_hop_crc(
    epoch: int,
    seq: int,
    flags: int,
    step: int,
    prob: int,
    avg: int,
    feat_bytes: bytes | None,
    pcm_le_bytes: bytes | None,
) -> int:
    header = struct.pack(
        "<IIBBBB",
        epoch & 0xFFFFFFFF,
        seq & 0xFFFFFFFF,
        flags & 0xFF,
        step & 0xFF,
        prob & 0xFF,
        avg & 0xFF,
    )
    crc = zlib.crc32(header, 0)
    if feat_bytes is not None:
        crc = zlib.crc32(feat_bytes, crc)
    if pcm_le_bytes is not None:
        crc = zlib.crc32(pcm_le_bytes, crc)
    return crc & 0xFFFFFFFF


def parse_trace_lines(
    items: Iterable[str | tuple[float, str]],
) -> TraceSession:
    session = TraceSession()
    open_epoch: TraceEpoch | None = None

    for item in items:
        if isinstance(item, tuple):
            ts, raw_line = item
        else:
            ts, raw_line = 0.0, item
        line = raw_line.strip()
        if line.startswith("board: "):
            line = line[len("board: ") :]

        has_trace = "slate.wake.trace" in line
        if not has_trace:
            if (m_perf := PERF_RE.match(line)) is not None:
                session.perf_records.append(
                    {
                        "timestamp": ts,
                        "inferences": int(m_perf.group(1)),
                        "infer_us_avg": int(m_perf.group(2)),
                        "infer_us_max": int(m_perf.group(3)),
                        "frontend_us_avg": int(m_perf.group(4)),
                        "frontend_us_max": int(m_perf.group(5)),
                        "cpu_percent": float(m_perf.group(6)),
                        "skipped": int(m_perf.group(7)),
                        "floor_db": float(m_perf.group(8)),
                        "dropped": int(m_perf.group(9)),
                        "stack": int(m_perf.group(10)),
                        "psram_free": int(m_perf.group(11)),
                        "internal_free": int(m_perf.group(12)),
                    }
                )
            continue

        if (m_begin := BEGIN_RE.match(line)) is not None:
            epoch_id = int(m_begin.group(1))
            ep = TraceEpoch(
                epoch=epoch_id,
                model_crc=int(m_begin.group(2), 16),
                model_size=int(m_begin.group(3)),
                stride=int(m_begin.group(4)),
                cutoff=int(m_begin.group(5)),
                window=int(m_begin.group(6)),
                warmup=int(m_begin.group(7)),
                pcm=bool(int(m_begin.group(8))),
                anchored=True,
            )
            session.epochs.append(ep)
            open_epoch = ep
            continue

        if (m_end := END_RE.match(line)) is not None:
            epoch_id = int(m_end.group(1))
            if open_epoch is None or open_epoch.epoch != epoch_id or open_epoch.ended:
                session.malformed_lines += 1
                continue
            open_epoch.ended = True
            open_epoch.reported_hops = int(m_end.group(2))
            open_epoch.reported_dropped = int(m_end.group(3))
            open_epoch = None
            continue

        m_hop = HOP_RE.match(line)
        if m_hop is None:
            session.malformed_lines += 1
            continue

        epoch_id = int(m_hop.group(1))
        seq = int(m_hop.group(2))
        flags = int(m_hop.group(3))
        step = int(m_hop.group(4))
        prob = int(m_hop.group(5))
        avg = int(m_hop.group(6))
        crc_wire = int(m_hop.group(7), 16)
        feat_str = m_hop.group(8)
        pcm_str = m_hop.group(9)

        if open_epoch is None or open_epoch.epoch != epoch_id or open_epoch.ended:
            ep = TraceEpoch(epoch=epoch_id, anchored=False)
            session.epochs.append(ep)
            open_epoch = ep
        else:
            ep = open_epoch

        valid = bool(flags & WAKE_TRACE_VALID)
        has_pcm = bool(flags & WAKE_TRACE_PCM)
        if valid == (feat_str == "-") or has_pcm != (pcm_str is not None):
            ep.crc_errors += 1
            continue

        try:
            feat_bytes = base64.b64decode(feat_str, validate=True) if valid else None
            pcm_bytes = base64.b64decode(pcm_str, validate=True) if has_pcm else None
        except Exception:
            ep.crc_errors += 1
            continue

        if valid and (feat_bytes is None or len(feat_bytes) != FEATURES):
            ep.crc_errors += 1
            continue
        if has_pcm and (pcm_bytes is None or len(pcm_bytes) != HOP_SAMPLES * 2):
            ep.crc_errors += 1
            continue

        expected_crc = compute_hop_crc(
            epoch_id, seq, flags, step, prob, avg, feat_bytes, pcm_bytes
        )
        if expected_crc != crc_wire:
            ep.crc_errors += 1
            continue

        expected_seq = 0 if not ep.hops else ep.hops[-1].seq + 1
        if seq != expected_seq:
            ep.seq_gaps += max(1, abs(seq - expected_seq))

        features = (
            list(struct.unpack(f"<{FEATURES}b", feat_bytes))
            if feat_bytes is not None
            else None
        )
        pcm = (
            list(struct.unpack(f"<{HOP_SAMPLES}h", pcm_bytes))
            if pcm_bytes is not None
            else None
        )
        ep.hops.append(
            TraceHopRecord(
                timestamp=ts,
                epoch=epoch_id,
                seq=seq,
                flags=flags,
                step=step,
                prob=prob,
                avg=avg,
                crc=crc_wire,
                features=features,
                pcm=pcm,
            )
        )

    return session


class ReplayHost:
    def __init__(self) -> None:
        binary = build_replay_binary()
        self.proc = subprocess.Popen(
            [str(binary)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._loaded_path: Path | None = None
        self._loaded_info: dict | None = None
        self._step_ms: int = 10

    def _call(self, payload: str) -> list[str]:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        write_error: list[BaseException] = []

        def writer() -> None:
            try:
                assert self.proc.stdin is not None
                self.proc.stdin.write(payload)
                self.proc.stdin.flush()
            except BaseException as exc:
                write_error.append(exc)

        wt = threading.Thread(target=writer, daemon=True)
        wt.start()
        out = []
        while True:
            line = self.proc.stdout.readline()
            if not line:
                wt.join(timeout=1.0)
                raise RuntimeError("slate.wake.replay: replay host exited unexpectedly")
            stripped = line.rstrip("\r\n")
            if stripped == "end":
                wt.join(timeout=2.0)
                if write_error:
                    raise RuntimeError(
                        f"slate.wake.replay: stdin write failed: {write_error[0]}"
                    )
                return out
            out.append(stripped)

    def load(
        self, model_path: Path, cutoff: int = 242, window: int = 4, warmup: int = 100
    ) -> dict:
        resolved = model_path.resolve()
        lines = self._call(f"load {cutoff} {window} {warmup} {resolved}\n")
        if not lines or not lines[0].startswith("ok "):
            raise RuntimeError(f"slate.wake.replay: model load failed: {lines}")
        _, crc_hex, size_s, stride_s, arena_s = lines[0].split()
        info = {
            "model_crc": int(crc_hex, 16),
            "model_size": int(size_s),
            "stride": int(stride_s),
            "arena_used": int(arena_s),
        }
        self._loaded_path = resolved
        self._loaded_info = info
        return dict(info)

    def load_or_configure(
        self, model_path: Path, cutoff: int = 242, window: int = 4, warmup: int = 100
    ) -> dict:
        resolved = model_path.resolve()
        if self._loaded_path == resolved and self._loaded_info is not None:
            lines = self._call(f"configure {cutoff} {window} {warmup}\n")
            if lines != ["ok"]:
                raise RuntimeError(f"slate.wake.replay: configure failed: {lines}")
            return dict(self._loaded_info)
        return self.load(resolved, cutoff=cutoff, window=window, warmup=warmup)

    def set_step_ms(self, step_ms: int) -> None:
        if step_ms not in (10, 20):
            raise ValueError(f"unsupported step_ms={step_ms}")
        if self._step_ms == step_ms:
            return
        lines = self._call(f"set_step_ms {step_ms}\n")
        if not lines or not lines[0].startswith("ok "):
            raise RuntimeError(f"slate.wake.replay: set_step_ms failed: {lines}")
        self._step_ms = step_ms

    def reset(self) -> None:
        lines = self._call("reset\n")
        if lines != ["ok"]:
            raise RuntimeError(f"slate.wake.replay: reset failed: {lines}")

    def replay_features(
        self,
        hops: list[
            tuple[bool, bool, list[int] | None]
            | tuple[bool, bool, bool, list[int] | None]
        ],
    ) -> list[tuple[int, bool, int, int, bool]]:
        results: list[tuple[int, bool, int, int, bool]] = []
        for start in range(0, len(hops), BATCH_HOPS):
            chunk = hops[start : start + BATCH_HOPS]
            buf = [f"replay_features {len(chunk)}\n"]
            for item in chunk:
                if len(item) == 3:
                    valid, armed, feat = item
                    speaking = False
                else:
                    valid, armed, speaking, feat = item
                if valid:
                    assert feat is not None and len(feat) == FEATURES
                    vals = " ".join(str(v) for v in feat)
                    buf.append(f"1 {1 if armed else 0} {1 if speaking else 0} {vals}\n")
                else:
                    buf.append(f"0 {1 if armed else 0} {1 if speaking else 0}\n")
            lines = self._call("".join(buf))
            for line in lines:
                st, inf, prob, avg, heard = (int(x) for x in line.split())
                results.append((st, bool(inf), prob, avg, bool(heard)))
        return results

    def replay_pcm(
        self,
        hops: list[tuple[bool, list[int]] | tuple[bool, bool, list[int]]],
    ) -> list[tuple[bool, int, bool, int, int, bool, list[int] | None]]:
        results: list[tuple[bool, int, bool, int, int, bool, list[int] | None]] = []
        for start in range(0, len(hops), BATCH_HOPS):
            chunk = hops[start : start + BATCH_HOPS]
            buf = [f"replay_pcm {len(chunk)}\n"]
            for item in chunk:
                if len(item) == 2:
                    armed, pcm = item
                    speaking = False
                else:
                    armed, speaking, pcm = item
                assert len(pcm) == self._step_ms * 16
                vals = " ".join(str(v) for v in pcm)
                buf.append(f"{1 if armed else 0} {1 if speaking else 0} {vals}\n")
            lines = self._call("".join(buf))
            for line in lines:
                parts = [int(x) for x in line.split()]
                valid = bool(parts[0])
                st = parts[1]
                inf = bool(parts[2])
                prob = parts[3]
                avg = parts[4]
                heard = bool(parts[5])
                feat = parts[6 : 6 + FEATURES] if valid else None
                results.append((valid, st, inf, prob, avg, heard, feat))
        return results

    def simulate_trace(
        self,
        epoch: int,
        include_pcm: bool,
        hops: list[tuple[bool, list[int]] | tuple[bool, bool, list[int]]],
    ) -> list[str]:
        buf = [f"simulate_trace {epoch} {1 if include_pcm else 0} {len(hops)}\n"]
        for item in hops:
            if len(item) == 2:
                armed, pcm = item
                speaking = False
            else:
                armed, speaking, pcm = item
            assert len(pcm) == HOP_SAMPLES
            vals = " ".join(str(v) for v in pcm)
            buf.append(f"{1 if armed else 0} {1 if speaking else 0} {vals}\n")
        return self._call("".join(buf))

    def close(self) -> None:
        if self.proc.stdin is not None:
            self.proc.stdin.close()
        if self.proc.stdout is not None:
            self.proc.stdout.close()
        self.proc.wait(timeout=10)

    def __enter__(self) -> "ReplayHost":
        return self

    def __exit__(self, *_) -> None:
        self.close()


def verify_epoch_bit_exact(
    host: ReplayHost, epoch: TraceEpoch, model_path: Path
) -> dict:
    info = host.load_or_configure(model_path, epoch.cutoff, epoch.window, epoch.warmup)
    model_matches = (
        epoch.anchored
        and info["model_crc"] == epoch.model_crc
        and info["model_size"] == epoch.model_size
        and info["stride"] == epoch.stride
    )

    replayed = host.replay_features(
        [(h.valid, h.armed, h.speaking, h.features) for h in epoch.hops]
    )

    step_mismatches = 0
    inferred_mismatches = 0
    prob_mismatches = 0
    max_prob_diff = 0
    avg_mismatches = 0
    max_avg_diff = 0
    heard_mismatches = 0
    first_mismatch = None

    for h, (st, inf, prob, avg, heard) in zip(epoch.hops, replayed, strict=True):
        p_diff = abs(h.prob - prob)
        a_diff = abs(h.avg - avg)
        max_prob_diff = max(max_prob_diff, p_diff)
        max_avg_diff = max(max_avg_diff, a_diff)
        bad = False
        if h.step != st:
            step_mismatches += 1
            bad = True
        if h.inferred != inf:
            inferred_mismatches += 1
            bad = True
        if p_diff != 0:
            prob_mismatches += 1
            bad = True
        if a_diff != 0:
            avg_mismatches += 1
            bad = True
        if h.heard != heard:
            heard_mismatches += 1
            bad = True
        if bad and first_mismatch is None:
            first_mismatch = {
                "seq": h.seq,
                "board": {
                    "step": h.step,
                    "inferred": h.inferred,
                    "prob": h.prob,
                    "avg": h.avg,
                    "heard": h.heard,
                },
                "host": {
                    "step": st,
                    "inferred": inf,
                    "prob": prob,
                    "avg": avg,
                    "heard": heard,
                },
            }

    pcm_report = None
    if epoch.hops and all(h.pcm is not None for h in epoch.hops):
        host.set_step_ms(10)
        host.reset()
        pcm_replayed = host.replay_pcm(
            [(h.armed, h.speaking, h.pcm or []) for h in epoch.hops]
        )
        feat_exact_hops = 0
        feat_max_diff = 0
        valid_mismatches = 0
        pcm_prob_max_diff = 0
        pcm_heard_mismatches = 0
        for h, (v_p, _, _, pr_p, _, hd_p, f_p) in zip(
            epoch.hops, pcm_replayed, strict=True
        ):
            if h.valid != v_p:
                valid_mismatches += 1
            elif h.valid and h.features is not None and f_p is not None:
                diffs = [abs(a - b) for a, b in zip(h.features, f_p, strict=True)]
                d_max = max(diffs)
                feat_max_diff = max(feat_max_diff, d_max)
                if d_max == 0:
                    feat_exact_hops += 1
            pcm_prob_max_diff = max(pcm_prob_max_diff, abs(h.prob - pr_p))
            if h.heard != hd_p:
                pcm_heard_mismatches += 1
        valid_total = sum(1 for h in epoch.hops if h.valid)
        pcm_report = {
            "valid_mismatches": valid_mismatches,
            "feature_exact_hops": feat_exact_hops,
            "feature_valid_hops": valid_total,
            "feature_exact_rate": round(feat_exact_hops / max(1, valid_total), 4),
            "feature_max_abs_diff": feat_max_diff,
            "pcm_prob_max_abs_diff": pcm_prob_max_diff,
            "pcm_heard_mismatches": pcm_heard_mismatches,
        }

    inferred_hops = sum(1 for h in epoch.hops if h.inferred)
    armed_hops = sum(1 for h in epoch.hops if h.armed)
    hops_match_end = epoch.ended and epoch.reported_hops == len(epoch.hops)
    bit_exact = (
        len(epoch.hops) > 0
        and inferred_hops > 0
        and armed_hops > 0
        and epoch.anchored
        and epoch.ended
        and model_matches
        and epoch.crc_errors == 0
        and epoch.seq_gaps == 0
        and epoch.reported_dropped == 0
        and hops_match_end
        and step_mismatches == 0
        and inferred_mismatches == 0
        and prob_mismatches == 0
        and avg_mismatches == 0
        and heard_mismatches == 0
    )

    return {
        "epoch": epoch.epoch,
        "hops": len(epoch.hops),
        "inferred_hops": inferred_hops,
        "armed_hops": armed_hops,
        "anchored": epoch.anchored,
        "ended": epoch.ended,
        "model_matches": model_matches,
        "board_model_crc": f"{epoch.model_crc:08x}",
        "host_model_crc": f"{info['model_crc']:08x}",
        "host_arena_used": info["arena_used"],
        "crc_errors": epoch.crc_errors,
        "seq_gaps": epoch.seq_gaps,
        "reported_dropped": epoch.reported_dropped,
        "hops_match_end": hops_match_end,
        "step_mismatches": step_mismatches,
        "inferred_mismatches": inferred_mismatches,
        "prob_mismatches": prob_mismatches,
        "max_prob_diff": max_prob_diff,
        "avg_mismatches": avg_mismatches,
        "max_avg_diff": max_avg_diff,
        "heard_mismatches": heard_mismatches,
        "first_mismatch": first_mismatch,
        "pcm_frontend": pcm_report,
        "bit_exact": bit_exact,
    }


def verify_trace(
    session: TraceSession, model_path: Path, host: ReplayHost | None = None
) -> dict:
    own = host is None
    if host is None:
        host = ReplayHost()
    try:
        epoch_results = [
            verify_epoch_bit_exact(host, ep, model_path) for ep in session.epochs
        ]
        cpu_max = max((p["cpu_percent"] for p in session.perf_records), default=None)
        dropped_hops = sum(p["dropped"] for p in session.perf_records)
        bit_exact = (
            bool(epoch_results)
            and session.malformed_lines == 0
            and dropped_hops == 0
            and all(r["bit_exact"] for r in epoch_results)
        )
        return {
            "bit_exact": bit_exact,
            "malformed_lines": session.malformed_lines,
            "epochs": epoch_results,
            "perf_samples": len(session.perf_records),
            "wake_cpu_percent_max": cpu_max,
            "dropped_hops": dropped_hops,
        }
    finally:
        if own:
            host.close()


def evaluate_model_on_trace(
    session: TraceSession,
    model_path: Path,
    cutoff: int | None = None,
    window: int | None = None,
    warmup: int | None = None,
    settle_s: float = 1.5,
    never_accepted: list[str] | None = None,
    force_armed: bool = True,
    host: ReplayHost | None = None,
) -> dict:
    own = host is None
    if host is None:
        host = ReplayHost()
    try:
        manifest_path = model_path.with_suffix(".json")
        if manifest_path.exists():
            manifest = json.loads(manifest_path.read_text())
            if cutoff is None:
                cutoff = int(manifest.get("probability_cutoff", 242))
            if window is None:
                window = int(manifest.get("sliding_window_size", 4))
            if warmup is None:
                warmup = int(manifest.get("warmup_slices", 100))
        cutoff = 242 if cutoff is None else cutoff
        window = 4 if window is None else window
        warmup = 100 if warmup is None else warmup

        trace_clean = (
            bool(session.epochs)
            and session.malformed_lines == 0
            and all(
                ep.crc_errors == 0
                and ep.seq_gaps == 0
                and ep.reported_dropped == 0
                and ep.ended
                for ep in session.epochs
            )
        )

        timed_results: list[tuple[float, int, int, bool]] = []
        arena_used = 0
        for ep in session.epochs:
            info = host.load_or_configure(model_path, cutoff, window, warmup)
            arena_used = max(arena_used, int(info["arena_used"]))
            replayed = host.replay_features(
                [
                    (
                        h.valid,
                        True if (force_armed and not h.speaking) else h.armed,
                        h.speaking,
                        h.features,
                    )
                    for h in ep.hops
                ]
            )
            for h, (_, _, prob, avg, heard) in zip(ep.hops, replayed, strict=True):
                eff_avg = 255 if heard else avg
                timed_results.append((h.timestamp, prob, eff_avg, heard))

        scored_trials = []
        for idx, t in enumerate(session.trials):
            t_start = float(t["started"])
            t_end = float(t["ended"]) + settle_s
            if idx + 1 < len(session.trials):
                next_start = float(session.trials[idx + 1]["started"])
                if t_end > next_start:
                    t_end = next_start
            win = [r for r in timed_results if t_start <= r[0] <= t_end]
            heard = any(r[3] for r in win)
            max_prob = max((r[1] for r in win), default=0)
            max_avg = max((r[2] for r in win), default=0)
            scored_trials.append(
                {
                    **t,
                    "heard": heard,
                    "max_prob": max_prob,
                    "score": round(max_avg / 255.0, 3),
                }
            )

        wakes = [t for t in scored_trials if t.get("kind") == "wake"]
        decoys = [t for t in scored_trials if t.get("kind") == "decoy"]
        forbid_list = (
            ["hey Siri", "hey Google", "Alexa", "today's date", "hey there"]
            if never_accepted is None
            else never_accepted
        )
        forbid_set = set(forbid_list)
        forbidden = sorted(
            {t["text"] for t in decoys if t["heard"] and t["text"] in forbid_set}
        )
        return {
            "model": str(model_path),
            "cutoff": cutoff,
            "window": window,
            "warmup": warmup,
            "host_arena_used": arena_used,
            "fits_board_arena": arena_used <= BOARD_ARENA_LIMIT,
            "trace_clean": trace_clean,
            "wake_count": len(wakes),
            "decoy_count": len(decoys),
            "wake_detection_rate": round(
                sum(t["heard"] for t in wakes) / max(1, len(wakes)), 3
            ),
            "decoy_accept_rate": round(
                sum(t["heard"] for t in decoys) / max(1, len(decoys)), 3
            ),
            "forbidden_decoys_accepted": forbidden,
            "trials": scored_trials,
        }
    finally:
        if own:
            host.close()


def read_wav_int16(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        if w.getnchannels() != 1 or w.getsampwidth() != 2 or w.getframerate() != 16000:
            raise ValueError(
                f"expected 16kHz mono s16 wav at {path}, got "
                f"ch={w.getnchannels()} sw={w.getsampwidth()} sr={w.getframerate()}"
            )
        return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").copy()


def summarize_pcm_and_features(
    pcm: np.ndarray, features: np.ndarray
) -> dict[str, float]:
    out: dict[str, float] = {}
    if len(pcm) > 0:
        arr = pcm.astype(np.float64)
        dc = float(np.mean(arr))
        ac = arr - dc
        rms = math.sqrt(float(np.mean(ac * ac)) + 1e-12) / 32768.0
        n_hops = len(arr) // HOP_SAMPLES
        if n_hops > 0:
            frames = arr[: n_hops * HOP_SAMPLES].reshape(-1, HOP_SAMPLES)
            hop_db = 20.0 * np.log10(
                np.sqrt(np.mean(frames * frames, axis=1)) / 32768.0 + 1e-6
            )
            p95_db = float(np.percentile(hop_db, 95))
        else:
            p95_db = -120.0
        out.update(
            {
                "seconds": round(len(pcm) / 16000.0, 2),
                "dc_lsb": round(dc, 2),
                "rms_dbfs": round(20.0 * math.log10(max(rms, 1e-6)), 2),
                "p95_dbfs": round(p95_db, 2),
                "peak": int(np.max(np.abs(arr))),
            }
        )
    if len(features) > 0:
        f = features.astype(np.float64)
        out["feat_low_0_9_mean"] = round(float(np.mean(f[:, :10])), 2)
        out["feat_mid_10_19_mean"] = round(float(np.mean(f[:, 10:20])), 2)
        out["feat_high_20_29_mean"] = round(float(np.mean(f[:, 20:30])), 2)
        out["feat_vhigh_30_39_mean"] = round(float(np.mean(f[:, 30:40])), 2)
        out["feat_p95"] = round(float(np.percentile(f, 95)), 2)
    return out


def save_trace_jsonl(
    path: Path, raw_lines: list[tuple[float, str]], trials: list[dict]
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as handle:
        for t in trials:
            handle.write(json.dumps({"kind": "trial", "trial": t}) + "\n")
        for ts, line in raw_lines:
            handle.write(json.dumps({"kind": "line", "t": ts, "line": line}) + "\n")


def load_trace_file(path: Path) -> TraceSession:
    text = path.read_text()
    lines: list[tuple[float, str]] = []
    trials: list[dict] = []
    first = text.lstrip()[:1]
    if first == "{":
        for row in text.split("\n"):
            if not row.strip():
                continue
            obj = json.loads(row)
            if obj.get("kind") == "trial":
                trials.append(obj["trial"])
            elif obj.get("kind") == "line":
                lines.append((float(obj.get("t", 0.0)), str(obj["line"])))
    else:
        for idx, row in enumerate(text.split("\n")):
            lines.append((idx * 0.01, row.rstrip("\r")))
    session = parse_trace_lines(lines)
    session.trials = trials
    return session


__all__ = [
    "BOARD_ARENA_LIMIT",
    "FEATURES",
    "HOP_SAMPLES",
    "ReplayHost",
    "TraceEpoch",
    "TraceHopRecord",
    "TraceSession",
    "WAKE_TRACE_ARMED",
    "WAKE_TRACE_HEARD",
    "WAKE_TRACE_INFERRED",
    "WAKE_TRACE_PCM",
    "WAKE_TRACE_SPEAKING",
    "WAKE_TRACE_VALID",
    "asdict",
    "build_replay_binary",
    "compute_hop_crc",
    "evaluate_model_on_trace",
    "load_trace_file",
    "parse_trace_lines",
    "read_wav_int16",
    "save_trace_jsonl",
    "summarize_pcm_and_features",
    "verify_epoch_bit_exact",
    "verify_trace",
]
