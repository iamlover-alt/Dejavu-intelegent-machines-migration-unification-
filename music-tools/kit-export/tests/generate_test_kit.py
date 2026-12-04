#!/usr/bin/env python3
"""Build a synthetic drum kit for kit-export tests and manual trials.

Every one-shot is 24-bit PCM WAV at 44.1 kHz, the storefront source of truth.
Also writes a Standard MIDI file at the kit root, another MIDI file in a
subfolder (the exporter must flatten it), a text MIDI map, a README, and notes.

Requires SoX and/or ffmpeg.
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


def minimal_midi_bytes(note: int = 36) -> bytes:
    """A tiny format-0 Standard MIDI file (MThd + one note)."""
    note &= 0x7F
    events = bytes(
        [
            0x00,
            0xFF,
            0x51,
            0x03,
            0x07,
            0xA1,
            0x20,  # tempo 500000 us/quarter
            0x00,
            0x90,
            note,
            64,  # note on
            0x60,
            0x80,
            note,
            0,  # note off
            0x00,
            0xFF,
            0x2F,
            0x00,  # end of track
        ]
    )
    header = b"MThd" + (6).to_bytes(4, "big") + (0).to_bytes(2, "big")
    header += (1).to_bytes(2, "big") + (96).to_bytes(2, "big")
    track = b"MTrk" + len(events).to_bytes(4, "big") + events
    return header + track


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
    """Write a complete synthetic kit into dest and return dest.

    All one-shots are 24-bit / 44.1 kHz PCM WAV so the exporter can keep
    that variant as a bit-identical copy. Channels still vary. One filename
    uses an uppercase .WAV suffix.
    """
    dest = dest.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "README.md").write_text(README_TEXT, encoding="utf-8")
    (dest / "MIDI_Map.txt").write_text(MIDI_MAP_TEXT, encoding="utf-8")
    (dest / "notes.txt").write_text(NOTES_TEXT, encoding="utf-8")
    (dest / "SyntheticKit.mid").write_bytes(minimal_midi_bytes(36))
    (dest / "extra").mkdir(exist_ok=True)
    (dest / "extra" / "drums.mid").write_bytes(minimal_midi_bytes(38))

    specs = [
        ("Kicks/kick_01.wav", 1, 0.20, 60.0),
        ("Kicks/kick_02.wav", 2, 0.18, 55.0),
        ("Snares/snare_01.WAV", 1, 0.15, 200.0),
        ("Snares/snare_02.wav", 1, 0.12, 180.0),
        ("Hats/hat_open.wav", 1, 0.25, 8000.0),
        ("Hats/hat_closed.wav", 2, 0.08, 9000.0),
    ]
    for rel, channels, seconds, freq in specs:
        write_audio(
            dest / rel,
            bits=24,
            rate=44100,
            channels=channels,
            seconds=seconds,
            freq=freq,
            encoding="pcm",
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

# Basename at the kit root after flatten. Source of drums.mid is extra/drums.mid.
EXPECTED_MIDI_ROOT_NAMES = ["SyntheticKit.mid", "drums.mid"]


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
