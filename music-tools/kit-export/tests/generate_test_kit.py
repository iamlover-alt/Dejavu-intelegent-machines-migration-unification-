#!/usr/bin/env python3
"""Build a synthetic drum kit for kit-export tests and manual trials.

Creates nested WAV/AIFF one-shots at mixed rates and bit depths, plus a text
MIDI map, README, and an extra notes file. Requires SoX and/or ffmpeg.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

# Keep amplitudes well below 0 dBFS so resampling/dither does not clip.
AMP = "0.4"


def have(tool: str) -> bool:
    return shutil.which(tool) is not None


def run(argv: list[str]) -> None:
    proc = subprocess.run(argv, check=False, text=True, capture_output=True)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"command failed: {' '.join(argv)}\n{detail}")


def sox_write(
    dest: Path,
    *,
    bits: int,
    rate: int,
    channels: int,
    seconds: float,
    freq: float,
    encoding: str = "pcm",
) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    argv = ["sox", "-n", "-b", str(bits), "-r", str(rate), "-c", str(channels)]
    if encoding == "float":
        argv += ["-e", "floating-point"]
    else:
        argv += ["-e", "signed-integer"]
    argv += [
        str(dest),
        "synth",
        f"{seconds:g}",
        "sine",
        f"{freq:g}",
        "vol",
        AMP,
        "fade",
        "t",
        "0.002",
        f"{seconds:g}",
        "0.01",
    ]
    run(argv)


def ffmpeg_write(
    dest: Path,
    *,
    bits: int,
    rate: int,
    channels: int,
    seconds: float,
    freq: float,
    encoding: str = "pcm",
    container: str = "wav",
) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if encoding == "float":
        codec = "pcm_f32le" if container == "wav" else "pcm_f32be"
    elif bits == 16:
        codec = "pcm_s16le" if container == "wav" else "pcm_s16be"
    elif bits == 24:
        codec = "pcm_s24le" if container == "wav" else "pcm_s24be"
    else:
        codec = "pcm_s32le" if container == "wav" else "pcm_s32be"
    channel_layout = "mono" if channels == 1 else "stereo"
    run(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={freq}:duration={seconds}:sample_rate={rate}",
            "-ac",
            str(channels),
            "-channel_layout",
            channel_layout,
            "-af",
            f"volume={AMP}",
            "-c:a",
            codec,
            str(dest),
        ]
    )


def write_audio(
    dest: Path,
    *,
    bits: int,
    rate: int,
    channels: int,
    seconds: float,
    freq: float,
    encoding: str = "pcm",
    prefer: str = "auto",
) -> None:
    ext = dest.suffix.lower()
    # SoX cannot write floating-point AIFF; use ffmpeg for that case.
    need_ff = encoding == "float" and ext in {".aif", ".aiff"}
    container = "aiff" if ext in {".aif", ".aiff"} else "wav"
    use = prefer
    if use == "auto":
        if need_ff and have("ffmpeg"):
            use = "ffmpeg"
        elif have("sox") and not need_ff:
            use = "sox"
        elif have("ffmpeg"):
            use = "ffmpeg"
        elif have("sox"):
            use = "sox"
        else:
            raise RuntimeError("need sox or ffmpeg to generate a test kit")
    if use == "sox":
        if need_ff:
            raise RuntimeError(f"SoX cannot write float AIFF ({dest}); use ffmpeg")
        sox_write(
            dest,
            bits=bits,
            rate=rate,
            channels=channels,
            seconds=seconds,
            freq=freq,
            encoding=encoding,
        )
    else:
        ffmpeg_write(
            dest,
            bits=bits,
            rate=rate,
            channels=channels,
            seconds=seconds,
            freq=freq,
            encoding=encoding,
            container=container,
        )


README_TEXT = """# Synthetic Test Kit

This is a fake README for kit-export tests. Do not edit during a test run.
The bytes of this file must be copied unchanged.

Line with unusual punctuation: café — “quotes” — 日本語
"""

MIDI_MAP_TEXT = """# MIDI Map — Synthetic Test Kit
# note  name            file
36      Kick 01         Kicks/kick_01.wav
37      Kick 02         Kicks/kick_02.wav
38      Snare 01        Snares/snare_01.wav
39      Snare 02        Snares/snare_02.wav
42      Hat Closed      Hats/hat_closed.wav
46      Hat Open        Hats/hat_open.wav
"""

NOTES_TEXT = "Session notes (other text file). Gain staging: peaks at -8 dBFS.\n"


def generate_test_kit(dest: Path, *, prefer: str = "auto") -> Path:
    """Write a complete synthetic kit into dest and return dest."""
    dest = dest.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "README.md").write_text(README_TEXT, encoding="utf-8")
    (dest / "MIDI_Map.txt").write_text(MIDI_MAP_TEXT, encoding="utf-8")
    (dest / "notes.txt").write_text(NOTES_TEXT, encoding="utf-8")

    # Mixed rates, depths, channels, and containers — including an uppercase .WAV.
    write_audio(
        dest / "Kicks" / "kick_01.wav",
        bits=16,
        rate=44100,
        channels=1,
        seconds=0.20,
        freq=60,
        prefer=prefer,
    )
    write_audio(
        dest / "Kicks" / "kick_02.aiff",
        bits=24,
        rate=48000,
        channels=2,
        seconds=0.18,
        freq=55,
        prefer=prefer,
    )
    write_audio(
        dest / "Snares" / "snare_01.WAV",
        bits=24,
        rate=96000,
        channels=1,
        seconds=0.15,
        freq=200,
        prefer=prefer,
    )
    write_audio(
        dest / "Snares" / "snare_02.aif",
        bits=16,
        rate=44100,
        channels=1,
        seconds=0.12,
        freq=180,
        prefer=prefer,
    )
    write_audio(
        dest / "Hats" / "hat_open.wav",
        bits=32,
        rate=48000,
        channels=1,
        seconds=0.25,
        freq=8000,
        encoding="float",
        prefer=prefer,
    )
    write_audio(
        dest / "Hats" / "hat_closed.aiff",
        bits=32,
        rate=96000,
        channels=2,
        seconds=0.08,
        freq=9000,
        encoding="float",
        prefer=prefer,
    )
    return dest


EXPECTED_AUDIO_RELPATHS = [
    "Hats/hat_closed.wav",
    "Hats/hat_open.wav",
    "Kicks/kick_01.wav",
    "Kicks/kick_02.wav",
    "Snares/snare_01.wav",
    "Snares/snare_02.wav",
]

EXPECTED_CHANNELS = {
    "Hats/hat_closed.wav": 2,
    "Hats/hat_open.wav": 1,
    "Kicks/kick_01.wav": 1,
    "Kicks/kick_02.wav": 2,
    "Snares/snare_01.wav": 1,
    "Snares/snare_02.wav": 1,
}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Generate a synthetic kit-export test kit")
    p.add_argument("dest", help="folder to write (created if needed)")
    p.add_argument("--engine", choices=("auto", "sox", "ffmpeg"), default="auto")
    args = p.parse_args(argv)
    path = generate_test_kit(Path(args.dest), prefer=args.engine)
    print(f"wrote synthetic kit to {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
