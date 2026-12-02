#!/usr/bin/env python3
"""Dejavú Intelligent Machines — sample-kit export pipeline.

Build a 24-bit / 48 kHz WAV master once per source sample, then derive five
additional WAV variants. A text MIDI map, README, and other non-audio text
files are copied byte-for-byte.

Stdlib only. Requires SoX (preferred) or ffmpeg on PATH.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import fnmatch
import hashlib
import io
import json
import os
import re
import shutil
import zipfile
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

PROG = "kit-export"
VERSION = "1.1.0"

AUDIO_EXTS = {".wav", ".aif", ".aiff"}
TEXT_EXTS = {
    ".txt",
    ".md",
    ".markdown",
    ".rst",
    ".csv",
    ".tsv",
    ".json",
    ".xml",
    ".yml",
    ".yaml",
    ".ini",
    ".cfg",
    ".nfo",
    ".sfz",
    ".asc",
    ".text",
    ".midimap",
    ".rtf",
    ".htm",
    ".html",
    ".css",
    ".license",
    ".licence",
}
SKIP_DIR_NAMES = {
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    "node_modules",
}
SKIP_FILE_NAMES = {".ds_store", "thumbs.db", "desktop.ini"}

DEFAULT_MIDI_MAP_GLOBS = ("*midi*map*.txt", "*midi*map*.text", "*.midimap")
DEFAULT_README_GLOBS = ("README*",)

# Peak at or above this is treated as a clipping warning (0 dBFS).
CLIP_PEAK_DB = -0.001
# Duration may shift by a couple of samples after resampling.
DURATION_TOLERANCE_SEC = 0.005


@dataclass(frozen=True)
class Variant:
    key: str
    rate: int
    bit_depth: int
    encoding: str  # "pcm" or "float"
    is_master: bool = False

    @property
    def folder_suffix(self) -> str:
        return self.key

    @property
    def label(self) -> str:
        if self.encoding == "float":
            return f"{self.bit_depth}-bit float / {self.rate_label}"
        return f"{self.bit_depth}-bit / {self.rate_label}"

    @property
    def rate_label(self) -> str:
        if self.rate == 44100:
            return "44.1 kHz"
        if self.rate % 1000 == 0:
            return f"{self.rate // 1000} kHz"
        return f"{self.rate} Hz"


# Master first; derivatives are built from it.
VARIANTS: tuple[Variant, ...] = (
    Variant("WAV_24bit_48kHz", 48000, 24, "pcm", is_master=True),
    Variant("WAV_24bit_44.1kHz", 44100, 24, "pcm"),
    Variant("WAV_16bit_48kHz", 48000, 16, "pcm"),
    Variant("WAV_16bit_44.1kHz", 44100, 16, "pcm"),
    Variant("WAV_32bitfloat_48kHz", 48000, 32, "float"),
    Variant("WAV_32bitfloat_44.1kHz", 44100, 32, "float"),
)

MASTER = VARIANTS[0]


@dataclass
class AudioInfo:
    path: str
    sample_rate: int
    channels: int
    bit_depth: int
    encoding: str
    duration_sec: float
    codec: str | None = None


@dataclass
class SourceFile:
    src: Path
    rel: Path  # relative path as found (original suffix)
    out_rel: Path  # relative path with .wav suffix


@dataclass
class CarryFile:
    src: Path
    rel: Path
    role: str  # midi_map | readme | other_text
    sha256: str
    size: int


@dataclass
class JobResult:
    ok: bool
    variant: str
    out_rel: str
    info: AudioInfo | None = None
    skipped: bool = False
    warnings: list[str] = field(default_factory=list)
    error: str | None = None


class ToolError(Exception):
    """Fatal, user-facing error (exit 1)."""


class UsageError(Exception):
    """Bad arguments (exit 2)."""


_print_lock = threading.Lock()


def log(msg: str) -> None:
    with _print_lock:
        print(msg, flush=True)


def log_warn(msg: str) -> None:
    with _print_lock:
        print(f"warning: {msg}", file=sys.stderr, flush=True)


def log_err(msg: str) -> None:
    with _print_lock:
        print(f"error: {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Paths and hashing
# ---------------------------------------------------------------------------

def posix(rel: Path) -> str:
    return rel.as_posix()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def is_skipped_dir(name: str) -> bool:
    return name in SKIP_DIR_NAMES or name.startswith(".")


def is_skipped_file(path: Path) -> bool:
    name = path.name
    if name.startswith("._"):
        return True
    if name.startswith(".") and name.lower() not in {"readme", "readme.md", "readme.txt"}:
        # Hidden files are skipped except a hidden README, which is unlikely.
        if not name.upper().startswith("README"):
            return True
    return name.lower() in SKIP_FILE_NAMES


def iter_files(root: Path) -> Iterable[Path]:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not is_skipped_dir(d))
        for name in sorted(filenames):
            p = Path(dirpath) / name
            if is_skipped_file(p):
                continue
            if p.is_file():
                yield p


def casefold_path(rel: Path) -> str:
    return posix(rel).casefold()


def matches_any_glob(rel: Path, globs: Sequence[str]) -> bool:
    name = rel.name
    path = posix(rel)
    for g in globs:
        # Case-insensitive glob against basename and full relative path.
        pat = g
        if fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(name.casefold(), pat.casefold()):
            return True
        if fnmatch.fnmatch(path, pat) or fnmatch.fnmatch(path.casefold(), pat.casefold()):
            return True
    return False


def is_audio_path(path: Path) -> bool:
    return path.suffix.lower() in AUDIO_EXTS


def looks_like_text(path: Path, sniff_bytes: int = 8192) -> bool:
    if path.suffix.lower() in TEXT_EXTS:
        return True
    # Extensionless or unknown: accept if it decodes as UTF-8/ASCII and has no NULs.
    try:
        data = path.read_bytes()[:sniff_bytes]
    except OSError:
        return False
    if not data or b"\x00" in data:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    # Reject if it looks like a known binary extension.
    if path.suffix.lower() in {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".pdf",
        ".zip",
        ".gz",
        ".wav",
        ".aif",
        ".aiff",
        ".mp3",
        ".flac",
        ".ogg",
        ".mid",
        ".midi",
        ".exe",
        ".dll",
        ".so",
        ".dylib",
    }:
        return False
    return path.suffix == "" or path.suffix.lower() in {".txt", ".md"} or not path.suffix


# ---------------------------------------------------------------------------
# Engine detection and subprocess helpers
# ---------------------------------------------------------------------------

def which_engine_tools() -> dict[str, dict[str, str | None]]:
    return {
        "sox": {"sox": shutil.which("sox"), "soxi": shutil.which("soxi")},
        "ffmpeg": {"ffmpeg": shutil.which("ffmpeg"), "ffprobe": shutil.which("ffprobe")},
    }


def engine_available(name: str, tools: dict[str, dict[str, str | None]]) -> bool:
    return all(tools[name].values())


def resolve_engine(choice: str) -> str:
    tools = which_engine_tools()
    sox_ok = engine_available("sox", tools)
    ff_ok = engine_available("ffmpeg", tools)
    if choice == "sox":
        if not sox_ok:
            missing = [k for k, v in tools["sox"].items() if not v]
            raise ToolError(
                "SoX was requested but is not available "
                f"(missing: {', '.join(missing)}). "
                "Install it with:  macOS: brew install sox    Linux: sudo apt install sox libsox-fmt-all"
            )
        return "sox"
    if choice == "ffmpeg":
        if not ff_ok:
            missing = [k for k, v in tools["ffmpeg"].items() if not v]
            raise ToolError(
                "ffmpeg was requested but is not available "
                f"(missing: {', '.join(missing)}). "
                "Install it with:  macOS: brew install ffmpeg    Linux: sudo apt install ffmpeg"
            )
        return "ffmpeg"
    if sox_ok:
        return "sox"
    if ff_ok:
        return "ffmpeg"
    raise ToolError(
        "Neither SoX nor ffmpeg is available on PATH. "
        "Install SoX (preferred):  macOS: brew install sox    Linux: sudo apt install sox libsox-fmt-all  "
        "Or install ffmpeg as a fallback:  macOS: brew install ffmpeg    Linux: sudo apt install ffmpeg"
    )


def run_cmd(
    argv: list[str],
    *,
    dry_run: bool = False,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    if dry_run:
        log("  $ " + " ".join(_quote(a) for a in argv))
        return subprocess.CompletedProcess(argv, 0, "", "")
    try:
        proc = subprocess.run(
            argv,
            check=False,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise ToolError(f"command not found: {argv[0]}") from exc
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise ToolError(
            f"command failed (exit {proc.returncode}): {' '.join(_quote(a) for a in argv)}"
            + (f"\n{detail}" if detail else "")
        )
    return proc


def _quote(arg: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_./:@%+=,-]+", arg):
        return arg
    return "'" + arg.replace("'", "'\\''") + "'"


# ---------------------------------------------------------------------------
# Probe / verify
# ---------------------------------------------------------------------------

def probe(path: Path, engine: str) -> AudioInfo:
    if engine == "sox":
        try:
            return probe_soxi(path)
        except ToolError:
            if shutil.which("ffprobe"):
                return probe_ffprobe(path)
            raise
    try:
        return probe_ffprobe(path)
    except ToolError:
        if shutil.which("soxi"):
            return probe_soxi(path)
        raise


def probe_soxi(path: Path) -> AudioInfo:
    proc = run_cmd(["soxi", str(path)], check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise ToolError(f"soxi could not read {path}: {detail or 'unknown error'}")
    text = proc.stdout
    channels = _soxi_int(text, r"Channels\s*:\s*(\d+)")
    rate = _soxi_int(text, r"Sample Rate\s*:\s*(\d+)")
    duration = _soxi_duration(text)
    enc_line = _soxi_str(text, r"Sample Encoding\s*:\s*(.+)")
    precision = _soxi_str(text, r"Precision\s*:\s*(\d+)\s*-?\s*bit")
    encoding, bit_depth = _parse_sox_encoding(enc_line, precision)
    return AudioInfo(
        path=str(path),
        sample_rate=rate,
        channels=channels,
        bit_depth=bit_depth,
        encoding=encoding,
        duration_sec=duration,
        codec=enc_line,
    )


def _soxi_int(text: str, pat: str) -> int:
    m = re.search(pat, text, re.IGNORECASE)
    if not m:
        raise ToolError(f"could not parse soxi field {pat!r} from:\n{text}")
    return int(m.group(1))


def _soxi_str(text: str, pat: str) -> str:
    m = re.search(pat, text, re.IGNORECASE)
    if not m:
        return ""
    return m.group(1).strip()


def _soxi_duration(text: str) -> float:
    m = re.search(r"Duration\s*:\s*\S+\s*=\s*(\d+)\s*samples", text, re.IGNORECASE)
    rate_m = re.search(r"Sample Rate\s*:\s*(\d+)", text, re.IGNORECASE)
    if m and rate_m and int(rate_m.group(1)) > 0:
        return int(m.group(1)) / int(rate_m.group(1))
    m = re.search(r"Duration\s*:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    if m:
        return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    raise ToolError(f"could not parse duration from soxi:\n{text}")


def _parse_sox_encoding(enc_line: str, precision: str) -> tuple[str, int]:
    low = enc_line.lower()
    if "floating" in low or "float" in low:
        bits_m = re.search(r"(\d+)\s*-?\s*bit", low)
        return "float", int(bits_m.group(1)) if bits_m else 32
    bits_m = re.search(r"(\d+)\s*-?\s*bit", low)
    if bits_m:
        return "pcm", int(bits_m.group(1))
    if precision:
        return "pcm", int(precision)
    raise ToolError(f"could not parse SoX encoding: {enc_line!r}")


def probe_ffprobe(path: Path) -> AudioInfo:
    proc = run_cmd(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(path),
        ],
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise ToolError(f"ffprobe could not read {path}: {detail or 'unknown error'}")
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise ToolError(f"ffprobe returned invalid JSON for {path}") from exc
    streams = [s for s in data.get("streams", []) if s.get("codec_type") == "audio"]
    if not streams:
        raise ToolError(f"no audio stream in {path}")
    s = streams[0]
    rate = int(float(s["sample_rate"]))
    channels = int(s.get("channels") or 0)
    duration = _ffprobe_duration(s, data.get("format") or {})
    encoding, bit_depth = _parse_ffmpeg_encoding(s)
    return AudioInfo(
        path=str(path),
        sample_rate=rate,
        channels=channels,
        bit_depth=bit_depth,
        encoding=encoding,
        duration_sec=duration,
        codec=s.get("codec_name"),
    )


def _ffprobe_duration(stream: dict[str, Any], fmt: dict[str, Any]) -> float:
    if stream.get("duration") is not None:
        return float(stream["duration"])
    if fmt.get("duration") is not None:
        return float(fmt["duration"])
    tb = stream.get("time_base")
    ts = stream.get("duration_ts")
    if tb and ts is not None and "/" in str(tb):
        num, den = str(tb).split("/", 1)
        if float(den) != 0:
            return float(ts) * float(num) / float(den)
    raise ToolError("could not parse duration from ffprobe")


def _parse_ffmpeg_encoding(stream: dict[str, Any]) -> tuple[str, int]:
    codec = (stream.get("codec_name") or "").lower()
    fmt = (stream.get("sample_fmt") or "").lower()
    bits = stream.get("bits_per_raw_sample") or stream.get("bits_per_sample")
    try:
        bits_i = int(bits) if bits not in (None, "N/A", "") else None
    except (TypeError, ValueError):
        bits_i = None
    if "pcm_f" in codec or fmt.startswith("flt") or fmt.startswith("dbl"):
        return "float", bits_i or (32 if "32" in codec or fmt in {"flt", "fltp"} else 64)
    if bits_i:
        return "pcm", bits_i
    m = re.search(r"pcm_s(\d+)", codec)
    if m:
        return "pcm", int(m.group(1))
    if fmt in {"s16", "s16p"}:
        return "pcm", 16
    if fmt in {"s32", "s32p"}:
        # 24-bit packed in s32 is normally accompanied by bits_per_raw_sample.
        return "pcm", 32
    raise ToolError(f"could not parse ffmpeg encoding from {codec=} {fmt=} {bits=}")


def verify_variant(info: AudioInfo, variant: Variant, channels: int, src_duration: float) -> list[str]:
    errors: list[str] = []
    if info.sample_rate != variant.rate:
        errors.append(f"sample rate {info.sample_rate} != {variant.rate}")
    if info.bit_depth != variant.bit_depth:
        errors.append(f"bit depth {info.bit_depth} != {variant.bit_depth}")
    if info.encoding != variant.encoding:
        errors.append(f"encoding {info.encoding} != {variant.encoding}")
    if channels and info.channels != channels:
        errors.append(f"channels {info.channels} != {channels} (source)")
    if src_duration > 0 and abs(info.duration_sec - src_duration) > max(
        DURATION_TOLERANCE_SEC, src_duration * 0.02
    ):
        errors.append(
            f"duration {info.duration_sec:.6f}s differs from source {src_duration:.6f}s"
        )
    return errors


# ---------------------------------------------------------------------------
# Clipping
# ---------------------------------------------------------------------------

_CLIP_RE = re.compile(r"clipped\s+(\d+)\s+samples", re.IGNORECASE)


def parse_clip_messages(stderr: str, stdout: str = "") -> list[str]:
    found: list[str] = []
    for line in (stderr + "\n" + stdout).splitlines():
        m = _CLIP_RE.search(line)
        if m:
            found.append(f"{int(m.group(1))} samples clipped ({line.strip()})")
    return found


def peak_db(path: Path, engine: str) -> float | None:
    try:
        if engine == "sox" and shutil.which("sox"):
            return peak_db_sox(path)
        if shutil.which("ffmpeg"):
            return peak_db_ffmpeg(path)
        if shutil.which("sox"):
            return peak_db_sox(path)
    except ToolError:
        return None
    return None


def peak_db_sox(path: Path) -> float | None:
    proc = run_cmd(["sox", str(path), "-n", "stats"], check=False)
    text = (proc.stderr or "") + "\n" + (proc.stdout or "")
    m = re.search(r"Pk lev dB\s+(-?\d+(?:\.\d+)?)", text)
    if not m:
        return None
    return float(m.group(1))


def peak_db_ffmpeg(path: Path) -> float | None:
    proc = run_cmd(
        [
            "ffmpeg",
            "-hide_banner",
            "-nostdin",
            "-i",
            str(path),
            "-af",
            "astats=metadata=1:reset=0:measure_perchannel=none",
            "-f",
            "null",
            "-",
        ],
        check=False,
    )
    text = (proc.stderr or "") + "\n" + (proc.stdout or "")
    matches = re.findall(r"Peak level dB:\s*(-inf|-?\d+(?:\.\d+)?)", text, re.IGNORECASE)
    if not matches:
        return None
    # Last overall value; skip -inf.
    for raw in reversed(matches):
        if raw.lower() == "-inf":
            continue
        return float(raw)
    return None


def clipping_warnings(path: Path, engine: str, convert_text: str = "") -> list[str]:
    warns = parse_clip_messages(convert_text)
    pk = peak_db(path, engine)
    if pk is not None and pk >= CLIP_PEAK_DB:
        warns.append(f"peak {pk:.2f} dBFS at or above 0 dBFS in {path.name}")
    return warns


# ---------------------------------------------------------------------------
# Conversion
# ---------------------------------------------------------------------------

def sox_convert_argv(src: Path, dest: Path, variant: Variant, *, from_master: bool) -> list[str]:
    # --no-dither disables SoX's automatic dither so we apply TPDF only for 16-bit.
    argv = ["sox", "--no-dither", str(src)]
    if variant.encoding == "float":
        argv += ["-b", "32", "-e", "floating-point"]
    else:
        argv += ["-b", str(variant.bit_depth), "-e", "signed-integer"]
    argv.append(str(dest))
    if not from_master or variant.rate != MASTER.rate:
        # High-quality resampler. Used whenever the source rate may differ,
        # and for every derivative whose rate is not the master rate.
        if _needs_rate(src, variant, from_master):
            argv += ["rate", "-v", str(variant.rate)]
    if variant.bit_depth == 16 and variant.encoding == "pcm":
        argv += ["dither", "-s"]  # sloped TPDF; 16-bit PCM only
    return argv


def _needs_rate(src: Path, variant: Variant, from_master: bool) -> bool:
    if from_master:
        return variant.rate != MASTER.rate
    # When building the master, always request the target rate via `rate -v`
    # if we cannot cheaply know the source rate; the caller may pass a hint
    # by only calling this for non-matching rates. We probe when needed at
    # the call site. Here, be conservative: include rate unless from_master
    # and rates match.
    return True


def sox_master_argv(src: Path, dest: Path, src_rate: int | None) -> list[str]:
    argv = [
        "sox",
        "--no-dither",
        str(src),
        "-b",
        "24",
        "-e",
        "signed-integer",
        str(dest),
    ]
    if src_rate is None or src_rate != MASTER.rate:
        argv += ["rate", "-v", str(MASTER.rate)]
    return argv


def ffmpeg_filter(variant: Variant, src_rate: int | None, *, from_master: bool) -> str | None:
    parts = ["aresample=resampler=soxr:precision=28:cheby=1"]
    need_rate = (from_master and variant.rate != MASTER.rate) or (
        not from_master and (src_rate is None or src_rate != variant.rate)
    )
    need_dither = variant.bit_depth == 16 and variant.encoding == "pcm"
    if not need_rate and not need_dither:
        return None
    if need_rate:
        parts[0] += f":osr={variant.rate}"
    if need_dither:
        # osf=s16 plus sloped TPDF. Only when reducing to 16-bit PCM.
        parts[0] += ":osf=s16:dither_method=triangular_hp"
    return parts[0]


def ffmpeg_codec(variant: Variant) -> str:
    if variant.encoding == "float":
        return "pcm_f32le"
    if variant.bit_depth == 16:
        return "pcm_s16le"
    if variant.bit_depth == 24:
        return "pcm_s24le"
    if variant.bit_depth == 32:
        return "pcm_s32le"
    raise ToolError(f"unsupported bit depth {variant.bit_depth}")


def ffmpeg_convert_argv(
    src: Path,
    dest: Path,
    variant: Variant,
    src_rate: int | None,
    *,
    from_master: bool,
) -> list[str]:
    argv = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-i",
        str(src),
    ]
    filt = ffmpeg_filter(variant, src_rate, from_master=from_master)
    if filt:
        argv += ["-af", filt]
    argv += ["-c:a", ffmpeg_codec(variant), str(dest)]
    return argv


def convert_file(
    src: Path,
    dest: Path,
    variant: Variant,
    engine: str,
    *,
    src_rate: int | None,
    from_master: bool,
    dry_run: bool,
) -> str:
    if dry_run:
        if engine == "sox":
            argv = (
                sox_master_argv(src, dest, src_rate)
                if variant.is_master and not from_master
                else sox_convert_argv(src, dest, variant, from_master=from_master)
            )
        else:
            argv = ffmpeg_convert_argv(
                src, dest, variant, src_rate, from_master=from_master
            )
        run_cmd(argv, dry_run=True)
        return ""

    dest.parent.mkdir(parents=True, exist_ok=True)
    # Atomic write to a sibling .wav so SoX/ffmpeg can infer the container.
    fd, tmp_name = tempfile.mkstemp(prefix="." + dest.name + ".", suffix=".wav", dir=dest.parent)
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        if engine == "sox":
            if variant.is_master and not from_master:
                argv = sox_master_argv(src, tmp, src_rate)
            else:
                argv = sox_convert_argv(src, tmp, variant, from_master=from_master)
        else:
            argv = ffmpeg_convert_argv(
                src, tmp, variant, src_rate, from_master=from_master
            )
        proc = run_cmd(argv, check=True)
        tmp.replace(dest)
        return (proc.stderr or "") + "\n" + (proc.stdout or "")
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------
# Scan input
# ---------------------------------------------------------------------------

def scan_input(
    input_dir: Path,
    midi_globs: Sequence[str],
    readme_globs: Sequence[str],
) -> tuple[list[SourceFile], list[CarryFile]]:
    if not input_dir.is_dir():
        raise ToolError(f"input directory does not exist or is not a directory: {input_dir}")

    sources: list[SourceFile] = []
    carried: list[CarryFile] = []
    out_keys: dict[str, Path] = {}
    out_keys_cf: dict[str, Path] = {}

    for path in iter_files(input_dir):
        rel = path.relative_to(input_dir)
        if is_audio_path(path):
            out_rel = rel.with_suffix(".wav")
            key = posix(out_rel)
            key_cf = casefold_path(out_rel)
            if key in out_keys:
                raise ToolError(
                    f"output name collision: {rel} and {out_keys[key]} would both "
                    f"become {key}. Rename one of the sources and retry."
                )
            if key_cf in out_keys_cf:
                other = out_keys_cf[key_cf]
                raise ToolError(
                    f"output name collision (case-insensitive, unsafe on macOS/Windows): "
                    f"{rel} and {other} would both become {key}. "
                    "Rename one of the sources and retry."
                )
            out_keys[key] = rel
            out_keys_cf[key_cf] = rel
            sources.append(SourceFile(src=path, rel=rel, out_rel=out_rel))
            continue

        role: str | None = None
        if matches_any_glob(rel, midi_globs):
            role = "midi_map"
        elif matches_any_glob(rel, readme_globs):
            role = "readme"
        elif looks_like_text(path):
            role = "other_text"
        if role is None:
            continue
        carried.append(
            CarryFile(
                src=path,
                rel=rel,
                role=role,
                sha256=sha256_file(path),
                size=path.stat().st_size,
            )
        )

    if not sources:
        raise ToolError(
            f"no WAV/AIFF samples found under {input_dir}. "
            "Expected .wav, .aif, or .aiff files (any case, subfolders OK)."
        )
    return sources, carried


def variant_dir(kit_root: Path, kit_name: str, variant: Variant) -> Path:
    return kit_root / f"{kit_name}_{variant.folder_suffix}"


def doc_destinations(kit_root: Path, rel: Path) -> list[Path]:
    # MIDI map, README, and other text live at the kit root only.
    return [kit_root / rel]


def variant_zip_path(kit_root: Path, kit_name: str, variant: Variant) -> Path:
    return kit_root / f"{kit_name}_{variant.folder_suffix}.zip"


# ZIP timestamps must be >= 1980-01-01. Fixed so reruns are byte-identical.
ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)
ZIP_COMPRESSLEVEL = 9
ZIP_FILE_ATTR = 0o644 << 16


def build_deterministic_zip(entries: list[tuple[str, bytes]]) -> bytes:
    """Build a zip whose bytes depend only on sorted names and file contents."""
    buf = io.BytesIO()
    with zipfile.ZipFile(
        buf, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=ZIP_COMPRESSLEVEL
    ) as zf:
        for name, data in sorted(entries, key=lambda item: item[0]):
            info = zipfile.ZipInfo(filename=name, date_time=ZIP_EPOCH)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3  # Unix
            info.external_attr = ZIP_FILE_ATTR
            zf.writestr(info, data)
    return buf.getvalue()


def zip_docs(carried: list[CarryFile]) -> list[CarryFile]:
    """Docs packed into each variant zip: MIDI map and README (not other text)."""
    return [c for c in carried if c.role in {"midi_map", "readme"}]


def write_variant_zip(
    kit_root: Path,
    kit_name: str,
    variant: Variant,
    sources: list[SourceFile],
    docs: list[CarryFile],
    *,
    force: bool,
    dry_run: bool,
) -> dict:
    folder = f"{kit_name}_{variant.folder_suffix}"
    dest = variant_zip_path(kit_root, kit_name, variant)
    entries: list[tuple[str, bytes]] = []
    if not dry_run:
        vdir = variant_dir(kit_root, kit_name, variant)
        for src in sources:
            wav = vdir / src.out_rel
            if not wav.is_file():
                raise ToolError(f"cannot zip {folder}: missing {src.out_rel}")
            entries.append((f"{folder}/{posix(src.out_rel)}", wav.read_bytes()))
        for doc in docs:
            # Docs sit at the zip root (same relative paths as the kit root)
            # so a buyer who downloads one variant still gets the MIDI map and README.
            entries.append((posix(doc.rel), (kit_root / doc.rel).read_bytes()))
        payload = build_deterministic_zip(entries)
        sha = hashlib.sha256(payload).hexdigest()
        members = [name for name, _ in sorted(entries, key=lambda item: item[0])]
    else:
        members = [f"{folder}/{posix(s.out_rel)}" for s in sources] + [posix(d.rel) for d in docs]
        members = sorted(members)
        payload = b""
        sha = None

    record = {
        "variant": variant.key,
        "path": dest.name,
        "members": members,
        "sha256": sha,
        "skipped": False,
    }

    if dry_run:
        log(f"  would write {dest.name} ({len(members)} entries)")
        return record

    if dest.exists() and not force:
        existing = dest.read_bytes()
        if hashlib.sha256(existing).hexdigest() == sha:
            record["skipped"] = True
            return record

    fd, tmp_name = tempfile.mkstemp(prefix="." + dest.name + ".", suffix=".zip", dir=dest.parent)
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        tmp.write_bytes(payload)
        tmp.replace(dest)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return record


def copy_carried(
    carried: list[CarryFile],
    kit_root: Path,
    *,
    force: bool,
    dry_run: bool,
) -> list[str]:
    warnings: list[str] = []
    for item in carried:
        dests = doc_destinations(kit_root, item.rel)
        for dest in dests:
            if dry_run:
                log(f"  copy {item.rel} -> {dest}  ({item.role}, sha256={item.sha256[:12]}…)")
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists() and not force:
                if dest.is_file() and sha256_file(dest) == item.sha256:
                    continue
                raise ToolError(
                    f"refusing to overwrite {dest} (content differs from {item.rel}). "
                    "Pass --force to replace."
                )
            shutil.copy2(item.src, dest)
            # Confirm byte-for-byte.
            if sha256_file(dest) != item.sha256:
                raise ToolError(f"copy of {item.rel} to {dest} is not byte-identical")
    return warnings


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------

def safe_kit_name(name: str) -> str:
    name = name.strip()
    if not name or name in {".", ".."} or "/" in name or "\\" in name:
        raise UsageError(f"invalid kit name: {name!r}")
    if name in {"dist", "build", "out", "target"}:
        # Not illegal as a kit name, but easy to lose on this box; warn via caller.
        pass
    return name


def default_jobs() -> int:
    n = os.cpu_count() or 2
    return max(1, n)


def output_exists_and_ok(
    dest: Path,
    variant: Variant,
    channels: int,
    duration: float,
    engine: str,
) -> bool:
    if not dest.is_file():
        return False
    info = probe(dest, engine)
    errs = verify_variant(info, variant, channels, duration)
    return not errs


def process_one_master(
    source: SourceFile,
    src_info: AudioInfo,
    kit_root: Path,
    kit_name: str,
    engine: str,
    *,
    force: bool,
    dry_run: bool,
) -> JobResult:
    dest = variant_dir(kit_root, kit_name, MASTER) / source.out_rel
    label = posix(source.out_rel)
    try:
        if not force and not dry_run and dest.exists():
            if output_exists_and_ok(
                dest, MASTER, src_info.channels, src_info.duration_sec, engine
            ):
                info = probe(dest, engine)
                return JobResult(
                    ok=True,
                    variant=MASTER.key,
                    out_rel=label,
                    info=info,
                    skipped=True,
                )
            raise ToolError(
                f"{dest} already exists but is not a valid {MASTER.label} master. "
                "Pass --force to overwrite."
            )
        text = convert_file(
            source.src,
            dest,
            MASTER,
            engine,
            src_rate=src_info.sample_rate,
            from_master=False,
            dry_run=dry_run,
        )
        if dry_run:
            return JobResult(ok=True, variant=MASTER.key, out_rel=label)
        info = probe(dest, engine)
        errs = verify_variant(info, MASTER, src_info.channels, src_info.duration_sec)
        if errs:
            raise ToolError(f"master verification failed for {label}: " + "; ".join(errs))
        warns = clipping_warnings(dest, engine, text)
        return JobResult(
            ok=True, variant=MASTER.key, out_rel=label, info=info, warnings=warns
        )
    except ToolError as exc:
        return JobResult(ok=False, variant=MASTER.key, out_rel=label, error=str(exc))


def process_one_derivative(
    source: SourceFile,
    src_info: AudioInfo,
    master_path: Path,
    master_info: AudioInfo,
    variant: Variant,
    kit_root: Path,
    kit_name: str,
    engine: str,
    *,
    force: bool,
    dry_run: bool,
) -> JobResult:
    dest = variant_dir(kit_root, kit_name, variant) / source.out_rel
    label = posix(source.out_rel)
    try:
        if not force and not dry_run and dest.exists():
            if output_exists_and_ok(
                dest, variant, src_info.channels, master_info.duration_sec, engine
            ):
                info = probe(dest, engine)
                return JobResult(
                    ok=True,
                    variant=variant.key,
                    out_rel=label,
                    info=info,
                    skipped=True,
                )
            raise ToolError(
                f"{dest} already exists but is not a valid {variant.label} export. "
                "Pass --force to overwrite."
            )
        text = convert_file(
            master_path,
            dest,
            variant,
            engine,
            src_rate=MASTER.rate,
            from_master=True,
            dry_run=dry_run,
        )
        if dry_run:
            return JobResult(ok=True, variant=variant.key, out_rel=label)
        info = probe(dest, engine)
        errs = verify_variant(info, variant, src_info.channels, master_info.duration_sec)
        if errs:
            raise ToolError(
                f"verification failed for {variant.key}/{label}: " + "; ".join(errs)
            )
        warns = clipping_warnings(dest, engine, text)
        return JobResult(
            ok=True, variant=variant.key, out_rel=label, info=info, warnings=warns
        )
    except ToolError as exc:
        return JobResult(ok=False, variant=variant.key, out_rel=label, error=str(exc))


def write_manifest(path: Path, payload: dict[str, Any], *, dry_run: bool) -> None:
    if dry_run:
        log(f"  would write manifest {path}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".partial")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def local_now_iso() -> str:
    # Box clock is America/Los_Angeles; include the offset.
    stamp = datetime.datetime.now().astimezone()
    return stamp.isoformat(timespec="seconds")


def export_kit(args: argparse.Namespace) -> int:
    input_dir = Path(args.input_dir).expanduser().resolve()
    output_dir = Path(args.output_dir).expanduser().resolve()
    kit_name = safe_kit_name(args.kit_name or input_dir.name)
    engine = resolve_engine(args.engine)
    jobs = args.jobs if args.jobs and args.jobs > 0 else default_jobs()
    force: bool = args.force
    dry_run: bool = args.dry_run
    no_zip: bool = args.no_zip
    midi_globs = tuple(args.midi_map_glob) if args.midi_map_glob else DEFAULT_MIDI_MAP_GLOBS
    readme_globs = tuple(args.readme_glob) if args.readme_glob else DEFAULT_README_GLOBS

    if output_dir == input_dir or input_dir in output_dir.parents:
        # Writing into the source tree is too easy to mix up. Allow writing
        # *beside* it, but not inside it, unless the user really wants a
        # sibling path that just happens to be named differently.
        if output_dir == input_dir or _is_inside(output_dir, input_dir):
            raise ToolError(
                f"output directory {output_dir} is inside the input kit {input_dir}. "
                "Choose a separate output path."
            )

    log(f"{PROG} {VERSION}")
    log(f"engine:    {engine} ({'requested' if args.engine != 'auto' else 'auto-detected'})")
    log(f"input:     {input_dir}")
    log(f"output:    {output_dir / kit_name}")
    log(f"kit name:  {kit_name}")
    log(f"jobs:      {jobs}")
    if dry_run:
        log("mode:      dry-run (no files will be written)")

    sources, carried = scan_input(input_dir, midi_globs, readme_globs)
    log(f"sources:   {len(sources)} audio file(s)")

    midi = [c for c in carried if c.role == "midi_map"]
    readmes = [c for c in carried if c.role == "readme"]
    others = [c for c in carried if c.role == "other_text"]
    if not midi:
        log_warn(
            "no text MIDI map found "
            f"(looked for {', '.join(midi_globs)}). Continuing without one."
        )
    else:
        for c in midi:
            log(f"midi map:  {posix(c.rel)}  ({c.size} bytes, sha256={c.sha256})")
    if not readmes:
        log_warn(
            "no README found "
            f"(looked for {', '.join(readme_globs)}). Continuing without one."
        )
    else:
        for c in readmes:
            log(f"readme:    {posix(c.rel)}  ({c.size} bytes, sha256={c.sha256})")
    if others:
        log("other text files (copied unchanged):")
        for c in others:
            log(f"  - {posix(c.rel)}  ({c.size} bytes, sha256={c.sha256})")

    # Probe every source up front so a bad file fails clearly before work.
    src_infos: dict[str, AudioInfo] = {}
    probe_errors: list[str] = []
    for src in sources:
        try:
            info = probe(src.src, engine)
            src_infos[posix(src.rel)] = info
            log(
                f"  source {posix(src.rel)}: {info.channels}ch "
                f"{info.bit_depth}-bit {info.encoding} {info.sample_rate} Hz "
                f"{info.duration_sec:.3f}s"
            )
        except ToolError as exc:
            probe_errors.append(str(exc))
    if probe_errors:
        for e in probe_errors:
            log_err(e)
        raise ToolError(f"{len(probe_errors)} source file(s) could not be read")

    kit_root = output_dir / kit_name
    if not dry_run:
        kit_root.mkdir(parents=True, exist_ok=True)

    copy_carried(carried, kit_root, force=force, dry_run=dry_run)

    warnings: list[str] = []
    errors: list[str] = []
    results: list[JobResult] = []

    # --- masters (from sources) ---
    log(f"building masters ({MASTER.label})…")
    master_ok: dict[str, tuple[SourceFile, AudioInfo, AudioInfo]] = {}

    def _master_job(src: SourceFile) -> JobResult:
        return process_one_master(
            src,
            src_infos[posix(src.rel)],
            kit_root,
            kit_name,
            engine,
            force=force,
            dry_run=dry_run,
        )

    results.extend(_run_jobs(sources, _master_job, jobs, desc="master"))
    for src, res in zip(sources, results):
        if res.warnings:
            warnings.extend(f"{MASTER.key}/{res.out_rel}: {w}" for w in res.warnings)
            for w in res.warnings:
                log_warn(f"{MASTER.key}/{res.out_rel}: {w}")
        if not res.ok:
            errors.append(res.error or f"master failed: {res.out_rel}")
            log_err(res.error or f"master failed: {res.out_rel}")
            continue
        if dry_run:
            continue
        assert res.info is not None
        master_path = variant_dir(kit_root, kit_name, MASTER) / src.out_rel
        master_ok[posix(src.rel)] = (src, src_infos[posix(src.rel)], res.info)
        # stash path via info.path
        res.info.path = str(master_path)

    derivatives = [v for v in VARIANTS if not v.is_master]
    deriv_jobs: list[Callable[[], JobResult]] = []
    for src in sources:
        key = posix(src.rel)
        if key not in master_ok and not dry_run:
            continue
        if dry_run:
            src_info = src_infos[key]
            master_info = src_info  # placeholder
            master_path = variant_dir(kit_root, kit_name, MASTER) / src.out_rel
        else:
            src, src_info, master_info = master_ok[key]
            master_path = Path(master_info.path)
        for variant in derivatives:
            # Bind loop vars in default args.
            def _job(
                s=src,
                si=src_info,
                mp=master_path,
                mi=master_info,
                v=variant,
            ) -> JobResult:
                return process_one_derivative(
                    s,
                    si,
                    mp,
                    mi,
                    v,
                    kit_root,
                    kit_name,
                    engine,
                    force=force,
                    dry_run=dry_run,
                )

            deriv_jobs.append(_job)

    if deriv_jobs:
        log(f"deriving {len(derivatives)} variants from masters…")
        deriv_results = _run_thunks(deriv_jobs, jobs)
        results.extend(deriv_results)
        for res in deriv_results:
            if res.warnings:
                warnings.extend(f"{res.variant}/{res.out_rel}: {w}" for w in res.warnings)
                for w in res.warnings:
                    log_warn(f"{res.variant}/{res.out_rel}: {w}")
            if not res.ok:
                errors.append(res.error or f"failed: {res.variant}/{res.out_rel}")
                log_err(res.error or f"failed: {res.variant}/{res.out_rel}")

    audio_outputs = []
    for res in results:
        if not res.ok or dry_run:
            continue
        entry: dict[str, Any] = {
            "variant": res.variant,
            "relpath": res.out_rel,
            "skipped": res.skipped,
        }
        if res.info:
            entry.update(
                {
                    "sample_rate": res.info.sample_rate,
                    "bit_depth": res.info.bit_depth,
                    "encoding": res.info.encoding,
                    "channels": res.info.channels,
                    "duration_sec": round(res.info.duration_sec, 6),
                    "verified": True,
                }
            )
        audio_outputs.append(entry)

    zip_records: list[dict] = []
    if no_zip:
        log("zips:      skipped (--no-zip)")
    elif errors and not dry_run:
        log_warn("skipping zip creation because some audio conversions failed")
    else:
        log("writing per-variant zips…")
        docs_for_zip = zip_docs(carried)
        for variant in VARIANTS:
            try:
                rec = write_variant_zip(
                    kit_root,
                    kit_name,
                    variant,
                    sources,
                    docs_for_zip,
                    force=force,
                    dry_run=dry_run,
                )
                zip_records.append(rec)
                if rec.get("skipped"):
                    log(f"  {rec['path']} (unchanged, skipped)")
            except ToolError as exc:
                errors.append(str(exc))
                log_err(str(exc))

    manifest = {
        "tool": PROG,
        "version": VERSION,
        "created_at": local_now_iso(),
        "engine": engine,
        "kit_name": kit_name,
        "input_dir": str(input_dir),
        "output_dir": str(kit_root),
        "jobs": jobs,
        "dry_run": dry_run,
        "zips": zip_records,
        "variants": [
            {
                "key": v.key,
                "folder": f"{kit_name}_{v.folder_suffix}",
                "sample_rate": v.rate,
                "bit_depth": v.bit_depth,
                "encoding": v.encoding,
                "is_master": v.is_master,
            }
            for v in VARIANTS
        ],
        "sources": [
            {
                "relpath": posix(s.rel),
                "output_relpath": posix(s.out_rel),
                "sample_rate": src_infos[posix(s.rel)].sample_rate,
                "bit_depth": src_infos[posix(s.rel)].bit_depth,
                "encoding": src_infos[posix(s.rel)].encoding,
                "channels": src_infos[posix(s.rel)].channels,
                "duration_sec": round(src_infos[posix(s.rel)].duration_sec, 6),
            }
            for s in sources
        ],
        "audio_outputs": audio_outputs,
        "carried_through": [
            {
                "role": c.role,
                "relpath": posix(c.rel),
                "sha256": c.sha256,
                "bytes": c.size,
                "destinations": [
                    _rel_to_kit(d, kit_root)
                    for d in doc_destinations(kit_root, c.rel)
                ],
            }
            for c in carried
        ],
        "warnings": warnings,
        "errors": errors,
    }

    manifest_path = Path(args.manifest).expanduser() if args.manifest else kit_root / "manifest.json"
    if args.manifest:
        manifest_path = manifest_path if manifest_path.is_absolute() else Path.cwd() / manifest_path
    write_manifest(manifest_path, manifest, dry_run=dry_run)

    n_audio_ok = sum(1 for r in results if r.ok)
    n_skip = sum(1 for r in results if r.ok and r.skipped)
    log(
        f"done: {n_audio_ok} audio output(s) ok"
        + (f" ({n_skip} skipped)" if n_skip else "")
        + f", {len(carried)} file(s) carried through"
        + ("" if no_zip or dry_run else f", {sum(1 for z in zip_records if not z.get('error'))} zip(s)")
        + (f", {len(warnings)} warning(s)" if warnings else "")
        + (f", {len(errors)} error(s)" if errors else "")
        + ("" if dry_run else f"\nmanifest: {manifest_path}")
    )
    if errors:
        return 1
    return 0


def _rel_to_kit(path: Path, kit_root: Path) -> str:
    try:
        return posix(path.relative_to(kit_root))
    except ValueError:
        return str(path)


def _is_inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _run_jobs(
    items: Sequence[Any],
    fn: Callable[[Any], JobResult],
    jobs: int,
    desc: str = "",
) -> list[JobResult]:
    thunks = [lambda item=item: fn(item) for item in items]
    return _run_thunks(thunks, jobs)


def _run_thunks(thunks: Sequence[Callable[[], JobResult]], jobs: int) -> list[JobResult]:
    if jobs <= 1 or len(thunks) <= 1:
        return [t() for t in thunks]
    # Preserve order.
    results: list[JobResult | None] = [None] * len(thunks)
    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
        fut_to_i = {pool.submit(t): i for i, t in enumerate(thunks)}
        for fut in concurrent.futures.as_completed(fut_to_i):
            i = fut_to_i[fut]
            try:
                results[i] = fut.result()
            except Exception as exc:  # noqa: BLE001 — surface unexpected worker errors
                results[i] = JobResult(
                    ok=False, variant="?", out_rel="?", error=f"internal error: {exc}"
                )
    assert all(r is not None for r in results)
    return [r for r in results if r is not None]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=PROG,
        description=(
            "Export a Dejavú sample kit: build a 24-bit/48 kHz WAV master from "
            "each source WAV/AIFF, derive five more bit-depth/sample-rate "
            "variants, and copy the text MIDI map and README unchanged."
        ),
        epilog=(
            "examples:\n"
            "  kit-export ./kits/VintageDrums ./exports\n"
            "  kit-export --engine ffmpeg --jobs 4 --force in/ out/\n"
            "  kit-export --dry-run --kit-name StudioKit in/ /tmp/kit-check\n"
            "  kit-export --no-zip in/ exports/\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("input_dir", help="kit folder of source WAV/AIFF samples plus MIDI map/README")
    p.add_argument("output_dir", help="parent folder; creates <output_dir>/<KitName>/…")
    p.add_argument(
        "--engine",
        choices=("auto", "sox", "ffmpeg"),
        default="auto",
        help="converter (default: auto; prefers SoX, then ffmpeg)",
    )
    p.add_argument(
        "--jobs",
        type=int,
        default=0,
        metavar="N",
        help="parallel conversions (default: number of CPUs)",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="overwrite existing outputs that would otherwise be skipped or refused",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="scan and print planned work without writing files",
    )
    p.add_argument(
        "--kit-name",
        default=None,
        metavar="NAME",
        help="kit folder name (default: the input directory's name)",
    )
    p.add_argument(
        "--no-zip",
        action="store_true",
        help="do not write the per-variant zip downloads",
    )
    p.add_argument(
        "--midi-map-glob",
        action="append",
        default=None,
        metavar="PATTERN",
        help=(
            "glob for the text MIDI map, matched case-insensitively against each "
            f"relative path and basename (repeatable). Default: {', '.join(DEFAULT_MIDI_MAP_GLOBS)}. "
            "If this flag is used, it replaces the defaults."
        ),
    )
    p.add_argument(
        "--readme-glob",
        action="append",
        default=None,
        metavar="PATTERN",
        help=(
            "glob for the README (repeatable). "
            f"Default: {', '.join(DEFAULT_README_GLOBS)}. "
            "If this flag is used, it replaces the defaults."
        ),
    )
    p.add_argument(
        "--manifest",
        default=None,
        metavar="PATH",
        help="manifest path (default: <output_dir>/<KitName>/manifest.json)",
    )
    p.add_argument("--version", action="version", version=f"{PROG} {VERSION}")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
        if args.jobs < 0:
            raise UsageError("--jobs must be >= 0")
        return export_kit(args)
    except UsageError as exc:
        log_err(str(exc))
        return 2
    except ToolError as exc:
        log_err(str(exc))
        return 1
    except KeyboardInterrupt:
        log_err("interrupted")
        return 130


if __name__ == "__main__":
    sys.exit(main())
