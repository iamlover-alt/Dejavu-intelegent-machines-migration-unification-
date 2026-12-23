#!/usr/bin/env python3
"""Dejavú Intelligent Machines — sample-kit export pipeline.

The source of truth is the kit's existing 24-bit / 44.1 kHz WAV files.
Every variant is derived from those source files in one step. Nothing is
upsampled to invent a 48 kHz master, and outputs are never chained through
another variant.

48 kHz files are resampled from the 44.1 kHz source and labeled as such.
16-bit PCM (WAV and AIFF) uses sloped TPDF dither. 32-bit float AIFF is
AIFF-C, because classic AIFF cannot store float.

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
import subprocess
import sys
import tempfile
import threading
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

PROG = "kit-export"
VERSION = "1.2.0"

# Storefront. Any other Gumroad host in a copied README or LICENSE is
# rewritten to this one. Do not point these at a different shop.
SHOP_HOST = "dejavumarket.gumroad.com"
SHOP_URL = "https://dejavumarket.gumroad.com"

SOURCE_RATE = 44100
SOURCE_BIT_DEPTH = 24
SOURCE_OF_TRUTH = "24-bit PCM WAV at 44.1 kHz"
DERIVATION_NOTE = (
    "Every variant is produced from the original source file in one step. "
    "Outputs are not chained through another variant. The 24-bit/44.1 kHz WAV "
    "is a straight copy when the source is already that format."
)
RATE_48_NOTE = (
    "48 kHz variants are resampled from the 24-bit/44.1 kHz source. "
    "They are not a master and were not created by upsampling to fake a "
    "higher-resolution recording."
)
# Classic AIFF cannot store float. SoX 14.4.2 warns "aiff can't encode
# Floating Point PCM" and silently writes 32-bit integer PCM if the output
# type is plain AIFF. Forcing AIFF-C (-t aifc / pcm_f32be) produces a file
# both soxi and ffprobe read back as 32-bit float (SoX 14.4.2, ffmpeg 6.1.1).
# soxi's Precision line shows 25-bit for that file; that is the mantissa
# width, not a 25-bit container. Verification uses the encoding, not that line.
FLOAT_AIFF_INCLUDED = True
FLOAT_AIFF_NOTE = (
    "32-bit float AIFF is written as AIFF-C (compression fl32, pcm_f32be), "
    "the AIFF-family container that actually stores float. Classic AIFF cannot. "
    "SoX 14.4.2 warns that plain AIFF cannot encode floating-point PCM and "
    "silently writes 32-bit integer PCM unless the output type is aifc. "
    "This tool forces SoX -t aifc and ffmpeg pcm_f32be, then verifies the "
    "file is 32-bit float. Checked with SoX 14.4.2 and ffmpeg 6.1.1."
)

AUDIO_EXTS = {".wav", ".aif", ".aiff"}
MIDI_EXTS = {".mid", ".midi"}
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
LICENSE_FILENAMES = {
    "license",
    "license.txt",
    "license.md",
    "license.markdown",
    "licence",
    "licence.txt",
    "licence.md",
    "licence.markdown",
    "copying",
    "copying.txt",
}
# Buyer-facing docs are placed at the kit root (basename only) and at the zip root.
FLAT_ROLES = {"readme", "midi_map", "license", "midi_file"}
ZIP_ROLES = FLAT_ROLES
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

_GUMROAD_URL_RE = re.compile(
    r"https?://(?:[a-z0-9-]+\.)*gumroad\.com",
    re.IGNORECASE,
)
# A bare host, not a suffix of a host we already rewrote and not the tail of a URL.
_GUMROAD_BARE_RE = re.compile(
    r"(?<![A-Za-z0-9@./-])(?:[a-z0-9-]+\.)*gumroad\.com",
    re.IGNORECASE,
)
_LICENSE_HEADING_RE = re.compile(r"^(#{1,6})\s+licen[cs]e\b", re.IGNORECASE)
_LICENSE_PLAIN_RE = re.compile(r"^licen[cs]e\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class Variant:
    key: str
    container: str  # "wav" or "aiff"
    rate: int
    bit_depth: int
    encoding: str  # "pcm" or "float"
    is_source_format: bool = False

    @property
    def folder_suffix(self) -> str:
        return self.key

    @property
    def extension(self) -> str:
        return ".aiff" if self.container == "aiff" else ".wav"

    @property
    def label(self) -> str:
        kind = "AIFF" if self.container == "aiff" else "WAV"
        if self.encoding == "float":
            body = f"{self.bit_depth}-bit float"
        else:
            body = f"{self.bit_depth}-bit"
        return f"{kind} {body} / {self.rate_label}"

    @property
    def rate_label(self) -> str:
        if self.rate == 44100:
            return "44.1 kHz"
        if self.rate % 1000 == 0:
            return f"{self.rate // 1000} kHz"
        return f"{self.rate} Hz"


def _variant_list() -> tuple[Variant, ...]:
    # Source format first. 48 kHz entries are resamples, not a master.
    items = [
        Variant("WAV_24bit_44.1kHz", "wav", 44100, 24, "pcm", is_source_format=True),
        Variant("WAV_24bit_48kHz", "wav", 48000, 24, "pcm"),
        Variant("WAV_16bit_44.1kHz", "wav", 44100, 16, "pcm"),
        Variant("WAV_16bit_48kHz", "wav", 48000, 16, "pcm"),
        Variant("WAV_32bitfloat_44.1kHz", "wav", 44100, 32, "float"),
        Variant("WAV_32bitfloat_48kHz", "wav", 48000, 32, "float"),
        Variant("AIFF_24bit_44.1kHz", "aiff", 44100, 24, "pcm"),
        Variant("AIFF_24bit_48kHz", "aiff", 48000, 24, "pcm"),
        Variant("AIFF_16bit_44.1kHz", "aiff", 44100, 16, "pcm"),
        Variant("AIFF_16bit_48kHz", "aiff", 48000, 16, "pcm"),
    ]
    if FLOAT_AIFF_INCLUDED:
        items.extend(
            [
                Variant("AIFF_32bitfloat_44.1kHz", "aiff", 44100, 32, "float"),
                Variant("AIFF_32bitfloat_48kHz", "aiff", 48000, 32, "float"),
            ]
        )
    return tuple(items)


VARIANTS: tuple[Variant, ...] = _variant_list()


def variant_note(variant: Variant) -> str:
    if variant.rate != SOURCE_RATE:
        return RATE_48_NOTE
    if variant.is_source_format:
        return (
            "Source format. Straight copy when the source is already a "
            "24-bit/44.1 kHz WAV."
        )
    if variant.container == "aiff" and variant.encoding == "float":
        return "Derived directly from the source as AIFF-C 32-bit float."
    return "Derived directly from the source in one conversion, not from another variant."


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


@dataclass
class CarryFile:
    src: Path
    rel: Path
    role: str  # midi_file | midi_map | readme | license | other_text
    sha256: str
    size: int


@dataclass
class PlacedFile:
    role: str
    relpath: str
    sha256: str
    size: int
    source_relpath: str | None = None
    generated: bool = False
    from_readme: bool = False
    shop_host_rewritten: bool = False


@dataclass
class JobResult:
    ok: bool
    variant: str
    out_rel: str
    source_rel: str = ""
    info: AudioInfo | None = None
    skipped: bool = False
    bit_identical_copy: bool = False
    resampled: bool = False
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
# Paths, hashing, shop host, license text
# ---------------------------------------------------------------------------

def posix(rel: Path) -> str:
    return rel.as_posix()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_skipped_dir(name: str) -> bool:
    return name in SKIP_DIR_NAMES or name.startswith(".")


def is_skipped_file(path: Path) -> bool:
    name = path.name
    if name.startswith("._"):
        return True
    if name.startswith(".") and name.lower() not in {"readme", "readme.md", "readme.txt"}:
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
        if fnmatch.fnmatch(name, g) or fnmatch.fnmatch(name.casefold(), g.casefold()):
            return True
        if fnmatch.fnmatch(path, g) or fnmatch.fnmatch(path.casefold(), g.casefold()):
            return True
    return False


def is_audio_path(path: Path) -> bool:
    return path.suffix.lower() in AUDIO_EXTS


def is_midi_path(path: Path) -> bool:
    return path.suffix.lower() in MIDI_EXTS


def is_license_name(name: str) -> bool:
    return name.casefold() in LICENSE_FILENAMES


def output_rel(source: SourceFile, variant: Variant) -> Path:
    return source.rel.with_suffix(variant.extension)


def is_canonical_source(info: AudioInfo, source: SourceFile) -> bool:
    """True when the file can be copied straight into the 24/44.1 WAV variant."""
    return (
        source.src.suffix.lower() == ".wav"
        and info.encoding == "pcm"
        and info.bit_depth == SOURCE_BIT_DEPTH
        and info.sample_rate == SOURCE_RATE
    )


def variant_uses_source_copy(variant: Variant, info: AudioInfo, source: SourceFile) -> bool:
    return variant.is_source_format and is_canonical_source(info, source)


def looks_like_text(path: Path, sniff_bytes: int = 8192) -> bool:
    if path.suffix.lower() in TEXT_EXTS:
        return True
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


def assert_standard_midi(path: Path, rel: Path) -> None:
    try:
        header = path.read_bytes()[:4]
    except OSError as exc:
        raise ToolError(f"could not read MIDI file {posix(rel)}: {exc}") from exc
    if header != b"MThd":
        raise ToolError(
            f"{posix(rel)} is not a Standard MIDI file (missing MThd header)."
        )


def rewrite_shop_hosts(text: str) -> str:
    """Point every Gumroad host at the Dejavú Market shop. Paths stay put."""

    def _url(match: re.Match[str]) -> str:
        return SHOP_URL

    text = _GUMROAD_URL_RE.sub(_url, text)

    def _bare(match: re.Match[str]) -> str:
        return SHOP_HOST

    return _GUMROAD_BARE_RE.sub(_bare, text)


def rewrite_text_bytes(data: bytes) -> tuple[bytes, bool]:
    """Rewrite shop hosts. Unchanged text is returned as the original bytes."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data, False
    rewritten = rewrite_shop_hosts(text)
    if rewritten == text:
        return data, False
    return rewritten.encode("utf-8"), True


def extract_license_wording(readme: str) -> str | None:
    """Return the README's license section, heading included, or None."""
    lines = readme.splitlines()
    start: int | None = None
    level: int | None = None
    for i, line in enumerate(lines):
        stripped = line.strip()
        heading = _LICENSE_HEADING_RE.match(stripped)
        if heading:
            start = i
            level = len(heading.group(1))
            break
        if _LICENSE_PLAIN_RE.match(stripped):
            start = i
            level = None
            break
    if start is None:
        return None
    end = len(lines)
    for j in range(start + 1, len(lines)):
        heading = re.match(r"^(#{1,6})\s+\S", lines[j].strip())
        if heading and (level is None or len(heading.group(1)) <= level):
            end = j
            break
    body = "\n".join(lines[start:end]).strip()
    return body or None


def default_license_text(readme_text: str | None) -> tuple[str, bool]:
    """License file body and whether it came from the README.

    When the README has no license section, the result only records the shop.
    It does not add license terms.
    """
    wording = extract_license_wording(readme_text) if readme_text else None
    if wording:
        text = rewrite_shop_hosts(wording).strip()
        if SHOP_URL not in text:
            text = text + "\n\nShop: " + SHOP_URL
        if not text.endswith("\n"):
            text += "\n"
        return text, True
    text = (
        "Dejavú Intelligent Machines\n"
        "\n"
        f"Shop: {SHOP_URL}\n"
        "\n"
        "No license text was supplied with this kit. "
        "This file does not add license terms.\n"
    )
    return text, False


def readme_text_from(carried: Sequence[CarryFile]) -> str | None:
    readmes = [c for c in carried if c.role == "readme"]
    if not readmes:
        return None
    data, _rewritten = rewrite_text_bytes(readmes[0].src.read_bytes())
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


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
                "Install it with:  macOS: brew install sox    "
                "Linux: sudo apt install sox libsox-fmt-all"
            )
        return "sox"
    if choice == "ffmpeg":
        if not ff_ok:
            missing = [k for k, v in tools["ffmpeg"].items() if not v]
            raise ToolError(
                "ffmpeg was requested but is not available "
                f"(missing: {', '.join(missing)}). "
                "Install it with:  macOS: brew install ffmpeg    "
                "Linux: sudo apt install ffmpeg"
            )
        return "ffmpeg"
    if sox_ok:
        return "sox"
    if ff_ok:
        return "ffmpeg"
    raise ToolError(
        "Neither SoX nor ffmpeg is available on PATH. "
        "Install SoX (preferred):  macOS: brew install sox    "
        "Linux: sudo apt install sox libsox-fmt-all  "
        "Or install ffmpeg as a fallback:  macOS: brew install ffmpeg    "
        "Linux: sudo apt install ffmpeg"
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
        bits = int(bits_m.group(1)) if bits_m else 32
        # soxi prints Precision "25-bit" for 32-bit float (mantissa + sign).
        # The container is still 32-bit float. Never treat 25 as the bit depth.
        if bits < 32:
            bits = 32
        return "float", bits
    bits_m = re.search(r"(\d+)\s*-?\s*bit", low)
    if bits_m:
        return "pcm", int(bits_m.group(1))
    if precision:
        prec = int(precision)
        if prec == 25:
            return "float", 32
        return "pcm", prec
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
    stream = streams[0]
    rate = int(float(stream["sample_rate"]))
    channels = int(stream.get("channels") or 0)
    duration = _ffprobe_duration(stream, data.get("format") or {})
    encoding, bit_depth = _parse_ffmpeg_encoding(stream)
    return AudioInfo(
        path=str(path),
        sample_rate=rate,
        channels=channels,
        bit_depth=bit_depth,
        encoding=encoding,
        duration_sec=duration,
        codec=stream.get("codec_name"),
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


def _ffmpeg_bits(stream: dict[str, Any]) -> int | None:
    bits = stream.get("bits_per_raw_sample") or stream.get("bits_per_sample")
    if bits in (None, "N/A", "", 0, "0"):
        return None
    try:
        return int(bits)
    except (TypeError, ValueError):
        return None


def _parse_ffmpeg_encoding(stream: dict[str, Any]) -> tuple[str, int]:
    codec = (stream.get("codec_name") or "").lower()
    fmt = (stream.get("sample_fmt") or "").lower()
    # Prefer the codec name. bits_per_raw_sample is often missing on float
    # AIFF-C, and a 24-bit AIFF stream can report a 32-bit sample_fmt.
    if "pcm_f64" in codec or fmt.startswith("dbl"):
        return "float", 64
    if "pcm_f32" in codec or "pcm_f" in codec or fmt in {"flt", "fltp"}:
        return "float", 32
    if "pcm_s24" in codec:
        return "pcm", 24
    if "pcm_s16" in codec or fmt in {"s16", "s16p"}:
        return "pcm", 16
    if "pcm_u8" in codec or fmt in {"u8", "u8p"}:
        return "pcm", 8
    bits = _ffmpeg_bits(stream)
    if "pcm_s32" in codec or fmt in {"s32", "s32p"}:
        return "pcm", bits or 32
    if bits:
        return "pcm", bits
    raise ToolError(f"could not parse ffmpeg encoding from {codec=} {fmt=} {bits=}")


def verify_variant(
    info: AudioInfo,
    variant: Variant,
    channels: int,
    src_duration: float,
) -> list[str]:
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
        match = _CLIP_RE.search(line)
        if match:
            found.append(f"{int(match.group(1))} samples clipped ({line.strip()})")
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
    match = re.search(r"Pk lev dB\s+(-?\d+(?:\.\d+)?)", text)
    if not match:
        return None
    return float(match.group(1))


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
# Conversion — always from the original source, never from another variant
# ---------------------------------------------------------------------------

def sox_convert_argv(
    src: Path,
    dest: Path,
    variant: Variant,
    src_rate: int | None,
) -> list[str]:
    # --no-dither disables SoX's automatic dither so TPDF is applied only for 16-bit.
    argv = ["sox", "--no-dither", str(src)]
    if variant.encoding == "float":
        argv += ["-b", "32", "-e", "floating-point"]
    else:
        argv += ["-b", str(variant.bit_depth), "-e", "signed-integer"]
    if variant.container == "aiff" and variant.encoding == "float":
        # Plain .aiff makes SoX drop float and write integer PCM. Force AIFF-C.
        argv += ["-t", "aifc"]
    argv.append(str(dest))
    if src_rate is None or src_rate != variant.rate:
        argv += ["rate", "-v", str(variant.rate)]
    if variant.bit_depth == 16 and variant.encoding == "pcm":
        argv += ["dither", "-s"]  # sloped TPDF; 16-bit PCM only
    return argv


def ffmpeg_filter(variant: Variant, src_rate: int | None) -> str | None:
    need_rate = src_rate is None or src_rate != variant.rate
    need_dither = variant.bit_depth == 16 and variant.encoding == "pcm"
    if not need_rate and not need_dither:
        return None
    filt = "aresample=resampler=soxr:precision=28:cheby=1"
    if need_rate:
        filt += f":osr={variant.rate}"
    if need_dither:
        filt += ":osf=s16:dither_method=triangular_hp"
    return filt


def ffmpeg_codec(variant: Variant) -> str:
    big = variant.container == "aiff"
    if variant.encoding == "float":
        return "pcm_f32be" if big else "pcm_f32le"
    if variant.bit_depth == 16:
        return "pcm_s16be" if big else "pcm_s16le"
    if variant.bit_depth == 24:
        return "pcm_s24be" if big else "pcm_s24le"
    if variant.bit_depth == 32:
        return "pcm_s32be" if big else "pcm_s32le"
    raise ToolError(f"unsupported bit depth {variant.bit_depth}")


def ffmpeg_convert_argv(
    src: Path,
    dest: Path,
    variant: Variant,
    src_rate: int | None,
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
    filt = ffmpeg_filter(variant, src_rate)
    if filt:
        argv += ["-af", filt]
    argv += ["-c:a", ffmpeg_codec(variant)]
    if variant.container == "aiff" and variant.encoding == "float":
        argv += ["-f", "aiff"]
    argv.append(str(dest))
    return argv


def atomic_write_bytes(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    suffix = dest.suffix if dest.suffix else ".tmp"
    fd, tmp_name = tempfile.mkstemp(prefix="." + dest.name + ".", suffix=suffix, dir=dest.parent)
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        tmp.write_bytes(data)
        os.chmod(tmp, 0o644)
        tmp.replace(dest)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def convert_file(
    src: Path,
    dest: Path,
    variant: Variant,
    engine: str,
    *,
    src_rate: int | None,
    dry_run: bool,
) -> str:
    """One conversion from the original source file. Never from another output."""
    if engine == "sox":
        argv = sox_convert_argv(src, dest, variant, src_rate)
    else:
        argv = ffmpeg_convert_argv(src, dest, variant, src_rate)
    if dry_run:
        run_cmd(argv, dry_run=True)
        return ""

    dest.parent.mkdir(parents=True, exist_ok=True)
    # Sibling temp keeps the real suffix so SoX/ffmpeg infer the container.
    fd, tmp_name = tempfile.mkstemp(
        prefix="." + dest.name + ".",
        suffix=variant.extension,
        dir=dest.parent,
    )
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        if engine == "sox":
            argv = sox_convert_argv(src, tmp, variant, src_rate)
        else:
            argv = ffmpeg_convert_argv(src, tmp, variant, src_rate)
        proc = run_cmd(argv, check=True)
        os.chmod(tmp, 0o644)
        tmp.replace(dest)
        return (proc.stderr or "") + "\n" + (proc.stdout or "")
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------
# Scan input
# ---------------------------------------------------------------------------

def _claim_flat_name(seen: dict[str, Path], rel: Path, kind: str) -> None:
    key = rel.name.casefold()
    if key in seen:
        raise ToolError(
            f"{kind} filename collision at the kit root: {posix(rel)} and "
            f"{posix(seen[key])} would both be copied as {rel.name}."
        )
    seen[key] = rel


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
    flat_names: dict[str, Path] = {}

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
            sources.append(SourceFile(src=path, rel=rel))
            continue

        role: str | None = None
        if is_midi_path(path):
            assert_standard_midi(path, rel)
            role = "midi_file"
        elif is_license_name(path.name):
            role = "license"
        elif matches_any_glob(rel, midi_globs):
            role = "midi_map"
        elif matches_any_glob(rel, readme_globs):
            role = "readme"
        elif looks_like_text(path):
            role = "other_text"
        if role is None:
            continue
        if role in FLAT_ROLES:
            _claim_flat_name(flat_names, rel, role.replace("_", " "))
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


def placed_rel(item: CarryFile) -> Path:
    if item.role in FLAT_ROLES:
        return Path(item.rel.name)
    return item.rel


def variant_dir(kit_root: Path, kit_name: str, variant: Variant) -> Path:
    return kit_root / f"{kit_name}_{variant.folder_suffix}"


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


def _zip_member_names(variant: Variant, sources: Sequence[SourceFile], docs: Sequence[PlacedFile]) -> list[str]:
    names = [posix(output_rel(src, variant)) for src in sources]
    names.extend(doc.relpath for doc in docs)
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise ToolError(
            f"zip entry name collision in {variant.key}: {', '.join(dupes)}"
        )
    return sorted(names)


def write_variant_zip(
    kit_root: Path,
    kit_name: str,
    variant: Variant,
    sources: list[SourceFile],
    docs: list[PlacedFile],
    *,
    force: bool,
    dry_run: bool,
) -> dict[str, Any]:
    """Zip audio plus buyer-facing docs at the archive root.

    Sample subfolders (Kicks/, Snares/, …) are kept. There is no variant
    folder and no kit folder wrapped around those files.
    """
    dest = variant_zip_path(kit_root, kit_name, variant)
    members = _zip_member_names(variant, sources, docs)
    if dry_run:
        log(f"  would write {dest.name} ({len(members)} entries at the zip root)")
        return {
            "variant": variant.key,
            "path": dest.name,
            "members": members,
            "sha256": None,
            "layout": "zip-root",
            "skipped": False,
        }

    by_name: dict[str, Path] = {}
    vdir = variant_dir(kit_root, kit_name, variant)
    for src in sources:
        by_name[posix(output_rel(src, variant))] = vdir / output_rel(src, variant)
    for doc in docs:
        by_name[doc.relpath] = kit_root / doc.relpath

    entries: list[tuple[str, bytes]] = []
    for name in members:
        path = by_name[name]
        if not path.is_file():
            raise ToolError(f"cannot zip {dest.name}: missing {name}")
        entries.append((name, path.read_bytes()))
    payload = build_deterministic_zip(entries)
    sha = sha256_bytes(payload)
    record: dict[str, Any] = {
        "variant": variant.key,
        "path": dest.name,
        "members": members,
        "sha256": sha,
        "layout": "zip-root",
        "skipped": False,
    }
    if dest.exists() and not force:
        existing = dest.read_bytes()
        if sha256_bytes(existing) == sha:
            record["skipped"] = True
            return record

    fd, tmp_name = tempfile.mkstemp(prefix="." + dest.name + ".", suffix=".zip", dir=dest.parent)
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        tmp.write_bytes(payload)
        os.chmod(tmp, 0o644)
        tmp.replace(dest)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return record


def _outgoing_bytes(item: CarryFile) -> tuple[bytes, bool]:
    raw = item.src.read_bytes()
    if item.role in {"readme", "license"}:
        return rewrite_text_bytes(raw)
    return raw, False


def copy_carried(
    carried: list[CarryFile],
    kit_root: Path,
    *,
    force: bool,
    dry_run: bool,
) -> list[PlacedFile]:
    placed: list[PlacedFile] = []
    for item in carried:
        dest_rel = placed_rel(item)
        data, rewritten = _outgoing_bytes(item)
        digest = sha256_bytes(data)
        record = PlacedFile(
            role=item.role,
            relpath=posix(dest_rel),
            sha256=digest,
            size=len(data),
            source_relpath=posix(item.rel),
            generated=False,
            shop_host_rewritten=rewritten,
        )
        placed.append(record)
        dest = kit_root / dest_rel
        if dry_run:
            note = " (shop host rewritten)" if rewritten else ""
            log(f"  copy {posix(item.rel)} -> {posix(dest_rel)}  ({item.role}{note})")
            continue
        if dest.exists() and not force and dest.is_file() and dest.read_bytes() == data:
            continue
        if dest.exists() and not force:
            raise ToolError(
                f"refusing to overwrite {dest} (content differs). Pass --force to replace."
            )
        atomic_write_bytes(dest, data)
        if dest.read_bytes() != data:
            raise ToolError(f"copy of {posix(item.rel)} to {dest} is not byte-identical")
    return placed


def ensure_license(
    carried: list[CarryFile],
    placed: list[PlacedFile],
    kit_root: Path,
    *,
    force: bool,
    dry_run: bool,
) -> PlacedFile | None:
    """Copy a kit LICENSE if one exists; otherwise write one at the kit root.

    Generated text uses the README license section when that section exists.
    It does not invent terms when the README has none.
    """
    existing = [p for p in placed if p.role == "license"]
    if existing:
        return existing[0]
    text, from_readme = default_license_text(readme_text_from(carried))
    data = text.encode("utf-8")
    record = PlacedFile(
        role="license",
        relpath="LICENSE",
        sha256=sha256_bytes(data),
        size=len(data),
        source_relpath=None,
        generated=True,
        from_readme=from_readme,
        shop_host_rewritten=False,
    )
    if dry_run:
        origin = "README license section" if from_readme else "shop notice only"
        log(f"  would write LICENSE ({origin}, {SHOP_URL})")
        return record
    dest = kit_root / "LICENSE"
    if not (dest.exists() and not force and dest.is_file() and dest.read_bytes() == data):
        if dest.exists() and not force:
            raise ToolError(
                f"refusing to overwrite {dest} (content differs). Pass --force to replace."
            )
        atomic_write_bytes(dest, data)
    return record


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------

def safe_kit_name(name: str) -> str:
    name = name.strip()
    if not name or name in {".", ".."} or "/" in name or "\\" in name:
        raise UsageError(f"invalid kit name: {name!r}")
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
    return not verify_variant(info, variant, channels, duration)


def process_one(
    source: SourceFile,
    src_info: AudioInfo,
    variant: Variant,
    kit_root: Path,
    kit_name: str,
    engine: str,
    *,
    force: bool,
    dry_run: bool,
) -> JobResult:
    dest = variant_dir(kit_root, kit_name, variant) / output_rel(source, variant)
    label = posix(output_rel(source, variant))
    source_rel = posix(source.rel)
    copy = variant_uses_source_copy(variant, src_info, source)
    resampled = src_info.sample_rate != variant.rate
    try:
        if dry_run:
            if copy:
                log(f"  copy {source_rel} -> {label} (bit-identical 24/44.1 WAV)")
            else:
                convert_file(
                    source.src,
                    dest,
                    variant,
                    engine,
                    src_rate=src_info.sample_rate,
                    dry_run=True,
                )
            return JobResult(
                ok=True,
                variant=variant.key,
                out_rel=label,
                source_rel=source_rel,
                bit_identical_copy=copy,
                resampled=resampled,
            )

        if not force and dest.exists():
            if copy and dest.is_file() and sha256_file(dest) == sha256_file(source.src):
                info = probe(dest, engine)
                return JobResult(
                    ok=True,
                    variant=variant.key,
                    out_rel=label,
                    source_rel=source_rel,
                    info=info,
                    skipped=True,
                    bit_identical_copy=True,
                    resampled=False,
                )
            if not copy and output_exists_and_ok(
                dest, variant, src_info.channels, src_info.duration_sec, engine
            ):
                info = probe(dest, engine)
                return JobResult(
                    ok=True,
                    variant=variant.key,
                    out_rel=label,
                    source_rel=source_rel,
                    info=info,
                    skipped=True,
                    bit_identical_copy=False,
                    resampled=resampled,
                )
            raise ToolError(
                f"{dest} already exists but does not match {variant.label}. "
                "Pass --force to overwrite."
            )

        if copy:
            atomic_write_bytes(dest, source.src.read_bytes())
            text = ""
            if dest.read_bytes() != source.src.read_bytes():
                raise ToolError(f"24/44.1 copy of {source_rel} is not bit-identical")
        else:
            # The input is the original source, not another variant's output.
            text = convert_file(
                source.src,
                dest,
                variant,
                engine,
                src_rate=src_info.sample_rate,
                dry_run=False,
            )
        info = probe(dest, engine)
        errs = verify_variant(info, variant, src_info.channels, src_info.duration_sec)
        if errs:
            raise ToolError(
                f"verification failed for {variant.key}/{label}: " + "; ".join(errs)
            )
        warns = clipping_warnings(dest, engine, text)
        return JobResult(
            ok=True,
            variant=variant.key,
            out_rel=label,
            source_rel=source_rel,
            info=info,
            bit_identical_copy=copy,
            resampled=resampled,
            warnings=warns,
        )
    except ToolError as exc:
        return JobResult(
            ok=False,
            variant=variant.key,
            out_rel=label,
            source_rel=source_rel,
            bit_identical_copy=copy,
            resampled=resampled,
            error=str(exc),
        )


def write_manifest(path: Path, payload: dict[str, Any], *, dry_run: bool) -> None:
    if dry_run:
        log(f"  would write manifest {path}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".partial")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def local_now_iso() -> str:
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
    allow_no_midi: bool = bool(getattr(args, "allow_no_midi", False))
    midi_globs = tuple(args.midi_map_glob) if args.midi_map_glob else DEFAULT_MIDI_MAP_GLOBS
    readme_globs = tuple(args.readme_glob) if args.readme_glob else DEFAULT_README_GLOBS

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
    log(f"shop:      {SHOP_URL}")
    log(f"jobs:      {jobs}")
    log(f"source:    {SOURCE_OF_TRUTH}")
    log("48 kHz:    resampled from the 44.1 kHz source (not a master)")
    if dry_run:
        log("mode:      dry-run (no files will be written)")

    sources, carried = scan_input(input_dir, midi_globs, readme_globs)
    log(f"sources:   {len(sources)} audio file(s)")

    midi_files = [c for c in carried if c.role == "midi_file"]
    midi_maps = [c for c in carried if c.role == "midi_map"]
    readmes = [c for c in carried if c.role == "readme"]
    licenses = [c for c in carried if c.role == "license"]
    others = [c for c in carried if c.role == "other_text"]
    if not midi_files and not allow_no_midi:
        raise ToolError(
            f"no MIDI file (.mid or .midi) found under {input_dir}. "
            "Every kit must include a MIDI file. "
            "Pass --allow-no-midi to export this kit without one."
        )
    if not midi_files:
        log_warn("no MIDI file (.mid/.midi); continuing because --allow-no-midi was set")
    else:
        for c in midi_files:
            log(f"midi file: {posix(c.rel)} -> {c.rel.name}  ({c.size} bytes)")
    if not midi_maps:
        log_warn(
            "no text MIDI map found "
            f"(looked for {', '.join(midi_globs)}). Continuing without one."
        )
    else:
        for c in midi_maps:
            log(f"midi map:  {posix(c.rel)}  ({c.size} bytes, sha256={c.sha256})")
    if not readmes:
        log_warn(
            "no README found "
            f"(looked for {', '.join(readme_globs)}). Continuing without one."
        )
    else:
        for c in readmes:
            log(f"readme:    {posix(c.rel)}  ({c.size} bytes, sha256={c.sha256})")
    if licenses:
        for c in licenses:
            log(f"license:   {posix(c.rel)} -> {c.rel.name}")
    else:
        log(f"license:   none in the kit; will write LICENSE pointing at {SHOP_URL}")
    if others:
        log("other text files (copied unchanged, not zipped):")
        for c in others:
            log(f"  - {posix(c.rel)}  ({c.size} bytes, sha256={c.sha256})")

    src_infos: dict[str, AudioInfo] = {}
    probe_errors: list[str] = []
    source_warnings: list[str] = []
    for src in sources:
        try:
            info = probe(src.src, engine)
            src_infos[posix(src.rel)] = info
            canonical = is_canonical_source(info, src)
            tag = "canonical 24/44.1 WAV" if canonical else "not canonical 24/44.1 WAV"
            log(
                f"  source {posix(src.rel)}: {info.channels}ch "
                f"{info.bit_depth}-bit {info.encoding} {info.sample_rate} Hz "
                f"{info.duration_sec:.3f}s ({tag})"
            )
            if not canonical:
                source_warnings.append(
                    f"{posix(src.rel)} is {info.bit_depth}-bit {info.encoding} "
                    f"{info.sample_rate} Hz ({src.src.suffix}), not a 24-bit/44.1 kHz WAV. "
                    "Every variant is still derived directly from this file. "
                    "The 24/44.1 WAV output will not be a bit-identical copy."
                )
        except ToolError as exc:
            probe_errors.append(str(exc))
    if probe_errors:
        for err in probe_errors:
            log_err(err)
        raise ToolError(f"{len(probe_errors)} source file(s) could not be read")
    for warning in source_warnings:
        log_warn(warning)

    kit_root = output_dir / kit_name
    if not dry_run:
        kit_root.mkdir(parents=True, exist_ok=True)

    placed = copy_carried(carried, kit_root, force=force, dry_run=dry_run)
    license_record = ensure_license(
        carried, placed, kit_root, force=force, dry_run=dry_run
    )
    if license_record is not None and license_record.generated:
        placed.append(license_record)

    warnings: list[str] = list(source_warnings)
    errors: list[str] = []
    results: list[JobResult] = []

    n_wav = sum(1 for v in VARIANTS if v.container == "wav")
    n_aiff = sum(1 for v in VARIANTS if v.container == "aiff")
    log(f"variants:  {len(VARIANTS)} ({n_wav} WAV, {n_aiff} AIFF), each from the source file")

    def _job(src: SourceFile, variant: Variant) -> JobResult:
        return process_one(
            src,
            src_infos[posix(src.rel)],
            variant,
            kit_root,
            kit_name,
            engine,
            force=force,
            dry_run=dry_run,
        )

    thunks: list[Callable[[], JobResult]] = []
    for src in sources:
        for variant in VARIANTS:
            def _bound(s: SourceFile = src, v: Variant = variant) -> JobResult:
                return _job(s, v)

            thunks.append(_bound)

    results.extend(_run_thunks(thunks, jobs))
    for res in results:
        if res.warnings:
            warnings.extend(f"{res.variant}/{res.out_rel}: {w}" for w in res.warnings)
            for w in res.warnings:
                log_warn(f"{res.variant}/{res.out_rel}: {w}")
        if not res.ok:
            errors.append(res.error or f"failed: {res.variant}/{res.out_rel}")
            log_err(res.error or f"failed: {res.variant}/{res.out_rel}")

    audio_outputs: list[dict[str, Any]] = []
    for res in results:
        if not res.ok or dry_run:
            continue
        entry: dict[str, Any] = {
            "variant": res.variant,
            "relpath": res.out_rel,
            "source_relpath": res.source_rel,
            "derived_from": "source",
            "bit_identical_copy": res.bit_identical_copy,
            "resampled": res.resampled,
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

    zip_docs = [p for p in placed if p.role in ZIP_ROLES]
    zip_records: list[dict[str, Any]] = []
    if no_zip:
        log("zips:      skipped (--no-zip)")
    elif errors and not dry_run:
        log_warn("skipping zip creation because some audio conversions failed")
    else:
        log("writing per-variant zips (audio and docs at the zip root)…")
        for variant in VARIANTS:
            try:
                rec = write_variant_zip(
                    kit_root,
                    kit_name,
                    variant,
                    sources,
                    zip_docs,
                    force=force,
                    dry_run=dry_run,
                )
                zip_records.append(rec)
                if rec.get("skipped"):
                    log(f"  {rec['path']} (unchanged, skipped)")
            except ToolError as exc:
                errors.append(str(exc))
                log_err(str(exc))

    manifest: dict[str, Any] = {
        "tool": PROG,
        "version": VERSION,
        "created_at": local_now_iso(),
        "engine": engine,
        "kit_name": kit_name,
        "input_dir": str(input_dir),
        "output_dir": str(kit_root),
        "shop_host": SHOP_HOST,
        "shop_url": SHOP_URL,
        "source_of_truth": SOURCE_OF_TRUTH,
        "derivation": DERIVATION_NOTE,
        "rate_48khz_note": RATE_48_NOTE,
        "float_aiff_included": FLOAT_AIFF_INCLUDED,
        "float_aiff_note": FLOAT_AIFF_NOTE,
        "jobs": jobs,
        "dry_run": dry_run,
        "allow_no_midi": allow_no_midi,
        "zips": zip_records,
        "variants": [
            {
                "key": v.key,
                "container": v.container,
                "folder": f"{kit_name}_{v.folder_suffix}",
                "sample_rate": v.rate,
                "bit_depth": v.bit_depth,
                "encoding": v.encoding,
                "is_source_format": v.is_source_format,
                "is_master": False,
                "resampled_from_44_1_source": v.rate != SOURCE_RATE,
                "note": variant_note(v),
            }
            for v in VARIANTS
        ],
        "sources": [
            {
                "relpath": posix(s.rel),
                "sample_rate": src_infos[posix(s.rel)].sample_rate,
                "bit_depth": src_infos[posix(s.rel)].bit_depth,
                "encoding": src_infos[posix(s.rel)].encoding,
                "channels": src_infos[posix(s.rel)].channels,
                "duration_sec": round(src_infos[posix(s.rel)].duration_sec, 6),
                "canonical_24_44_1_wav": is_canonical_source(src_infos[posix(s.rel)], s),
            }
            for s in sources
        ],
        "audio_outputs": audio_outputs,
        "carried_through": [
            {
                "role": p.role,
                "relpath": p.relpath,
                "source_relpath": p.source_relpath,
                "sha256": p.sha256,
                "bytes": p.size,
                "generated": p.generated,
                "from_readme": p.from_readme,
                "shop_host_rewritten": p.shop_host_rewritten,
            }
            for p in placed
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
    n_copy = sum(1 for r in results if r.ok and r.bit_identical_copy)
    log(
        f"done: {n_audio_ok} audio output(s) ok"
        + (f" ({n_copy} bit-identical 24/44.1 cop{'y' if n_copy == 1 else 'ies'})" if n_copy else "")
        + (f" ({n_skip} skipped)" if n_skip else "")
        + f", {len(placed)} file(s) at the kit root"
        + ("" if no_zip or dry_run else f", {len(zip_records)} zip(s)")
        + (f", {len(warnings)} warning(s)" if warnings else "")
        + (f", {len(errors)} error(s)" if errors else "")
        + ("" if dry_run else f"\nmanifest: {manifest_path}")
    )
    if errors:
        return 1
    return 0


def _is_inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _run_thunks(thunks: Sequence[Callable[[], JobResult]], jobs: int) -> list[JobResult]:
    if jobs <= 1 or len(thunks) <= 1:
        return [t() for t in thunks]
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
            "Export a Dejavú sample kit from its 24-bit/44.1 kHz WAVs. "
            "Each variant (WAV and AIFF) is derived directly from those "
            "sources. 48 kHz outputs are resampled from 44.1 kHz and are "
            "not a master. A MIDI file is required unless --allow-no-midi."
        ),
        epilog=(
            "examples:\n"
            "  kit-export ./kits/VintageDrums ./exports\n"
            "  kit-export --engine ffmpeg --jobs 4 --force in/ out/\n"
            "  kit-export --dry-run --kit-name StudioKit in/ /tmp/kit-check\n"
            "  kit-export --allow-no-midi --no-zip in/ exports/\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "input_dir",
        help="kit folder of 24-bit/44.1 kHz WAV sources, a MIDI file, and README",
    )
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
        "--allow-no-midi",
        action="store_true",
        help="export even when the kit has no .mid or .midi file (default: fail)",
    )
    p.add_argument(
        "--midi-map-glob",
        action="append",
        default=None,
        metavar="PATTERN",
        help=(
            "glob for the text MIDI map, matched case-insensitively against each "
            f"relative path and basename (repeatable). Default: {', '.join(DEFAULT_MIDI_MAP_GLOBS)}. "
            "If this flag is used, it replaces the defaults. This is the text map, "
            "not the required .mid/.midi file."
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
