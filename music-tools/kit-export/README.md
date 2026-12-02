# kit-export

Repeatable sample-kit export pipeline for Dejavú Intelligent Machines music products (drum kits and samplers).

Given a folder of source WAV/AIFF one-shots plus a text MIDI map and README, this tool:

1. Builds a **24-bit PCM WAV @ 48 kHz master** once per source file.
2. Derives **five additional WAV exports from that master** (never from the original source):
   - 24-bit / 44.1 kHz
   - 16-bit / 48 kHz
   - 16-bit / 44.1 kHz
   - 32-bit float / 48 kHz
   - 32-bit float / 44.1 kHz
3. Copies the MIDI map, README, and any other non-audio text files **byte-for-byte unchanged** to the kit root (not into each variant folder).
4. Writes a **zip per variant** (`<KitName>_WAV_24bit_48kHz.zip`, and so on). Each zip contains that variant’s folder plus the top-level MIDI map and README, so a buyer gets the docs with any single download. Zips are deterministic (sorted entries, fixed timestamps) so a rerun is byte-identical.
5. Writes a `manifest.json` with per-file format, rate, bit depth, duration, SHA-256 of every carried-through file, and the zips. Every audio output is verified with `soxi` or `ffprobe`.

Python 3, standard library only. macOS and Linux. SoX is the preferred converter; ffmpeg is an automatic fallback.

This is a build-only tool: it writes a local folder tree. It does not publish, upload, or deploy anything.

## Requirements

- Python 3.10+ (3.9 may work; tests are run on 3.13)
- **SoX** (preferred), or **ffmpeg** with libsoxr

Install the converter:

```bash
# macOS
brew install sox          # preferred
brew install ffmpeg       # fallback (or in addition)

# Debian / Ubuntu
sudo apt install sox libsox-fmt-all
sudo apt install ffmpeg
```

`soxi` ships with SoX; `ffprobe` ships with ffmpeg. Both probe tools are required for the engine you use.

## Usage

```bash
# From this repo:
./kit-export <input_dir> <output_dir>

# Equivalent:
python3 kit_export.py <input_dir> <output_dir>
```

`<input_dir>` is the kit folder (source samples, MIDI map, README).  
`<output_dir>` is the parent of the exported kit: the tool creates `<output_dir>/<KitName>/`.

```bash
./kit-export ./kits/VintageDrums ./exports
./kit-export --engine ffmpeg --jobs 4 --force ./kits/VintageDrums ./exports
./kit-export --dry-run --kit-name StudioKit ./kits/VintageDrums /tmp/kit-check
./kit-export --no-zip ./kits/VintageDrums ./exports
```

### Flags

| Flag | Default | Meaning |
|------|---------|---------|
| `--engine auto\|sox\|ffmpeg` | `auto` | Auto prefers SoX, then ffmpeg. |
| `--jobs N` | number of CPUs | Parallel conversions. `1` is serial. |
| `--force` | off | Overwrite existing outputs. |
| `--dry-run` | off | Scan and print the plan; write nothing. |
| `--kit-name NAME` | input folder name | Name used in the output tree. |
| `--no-zip` | off | Skip writing the per-variant zip downloads. |
| `--midi-map-glob PATTERN` | `*midi*map*.txt`, `*midi*map*.text`, `*.midimap` | Repeatable. If present, **replaces** the defaults. Case-insensitive, matched against basename and relative path. |
| `--readme-glob PATTERN` | `README*` | Repeatable. If present, **replaces** the defaults. |
| `--manifest PATH` | `<output>/<KitName>/manifest.json` | Manifest location. |

Exit codes: `0` success (warnings are OK), `1` any conversion or validation error, `2` bad arguments, `130` interrupted.

The run is **idempotent**. A second run skips outputs that already exist and verify as the correct format. Pass `--force` to rebuild. The tool refuses to write inside the input folder, and it fails clearly on missing converters, unreadable files, and name collisions (for example `kick.wav` and `kick.aif` in the same folder, or two names that differ only by case).

## Input

- Audio: `.wav`, `.aif`, `.aiff` (any case), including nested folders such as `Kicks/` and `Snares/`. Relative subfolders and basenames are preserved; the output suffix is always `.wav`.
- Text MIDI map: files matching the MIDI-map globs (for example `MIDI_Map.txt`, `kit midimap.txt`, `drums.midimap`).
- README: files matching `README*` (for example `README`, `README.md`, `readme.txt`).
- Other non-audio text (`.txt`, `.md`, `.csv`, `.sfz`, extensionless UTF-8 text, and similar) is also copied unchanged and listed in the log and manifest.
- Hidden / junk files (`.git`, `.DS_Store`, `._*`, `Thumbs.db`) are ignored.

If no MIDI map or README is found, the tool warns and continues. If no audio is found, it exits with an error.

## Output layout

```
<output_dir>/
  <KitName>/
    manifest.json
    README.md                         # default: kit root only
    MIDI_Map.txt
    notes.txt                         # other text, if present
    <KitName>_WAV_24bit_48kHz/        # master (sources → here first)
      Kicks/kick_01.wav
      Snares/snare_01.wav
      Hats/hat_open.wav
    <KitName>_WAV_24bit_44.1kHz/      # derived from the 24/48 master
      Kicks/kick_01.wav
      …
    <KitName>_WAV_16bit_48kHz/
    <KitName>_WAV_16bit_44.1kHz/
    <KitName>_WAV_32bitfloat_48kHz/
    <KitName>_WAV_32bitfloat_44.1kHz/
    <KitName>_WAV_24bit_48kHz.zip
    <KitName>_WAV_24bit_44.1kHz.zip
    <KitName>_WAV_16bit_48kHz.zip
    <KitName>_WAV_16bit_44.1kHz.zip
    <KitName>_WAV_32bitfloat_48kHz.zip
    <KitName>_WAV_32bitfloat_44.1kHz.zip
```

Each zip contains the matching variant folder and the kit-root MIDI map and README (other text files such as session notes stay at the kit root only). Example:

```
VintageDrums_WAV_24bit_48kHz.zip
  VintageDrums_WAV_24bit_48kHz/Kicks/kick_01.wav
  …
  README.md
  MIDI_Map.txt
```

Zips use sorted member names, a fixed 1980-01-01 timestamp, and stable Unix attributes so a second run (without `--force`) is skipped when the zip would be unchanged, and a forced rebuild is byte-identical. Pass `--no-zip` to skip them.

## Conversion and dither

- **Master first.** Every derivative is converted from the 24-bit / 48 kHz master, not from the original source. That keeps the five extra formats consistent and avoids stacked generation loss.
- **Resampling.** SoX uses `rate -v` (very high quality). ffmpeg uses the soxr resampler with `precision=28` and Chebyshev (`cheby=1`) mode. Rate conversion is skipped when the rate already matches.
- **No gain change.** The tool never normalizes, never applies `vol`, and never uses SoX `--guard` / `-G`. Channel count is preserved.
- **Dither.** Sloped triangular PDF (TPDF) dither is applied **only** when reducing to 16-bit PCM:
  - SoX: global `--no-dither`, then the `dither -s` effect (sloped TPDF) on 16-bit outputs.
  - ffmpeg: `dither_method=triangular_hp` on the aresample filter, and only for 16-bit outputs.
  - No dither on 24-bit PCM or 32-bit float outputs (SoX auto-dither is disabled with `--no-dither`).
- **Clipping.** Converter messages that report clipped samples are surfaced as warnings, and a peak at or above 0 dBFS is warned. Warnings do not fail the run.
- **Verification.** Each written WAV is probed with `soxi` or `ffprobe` and checked for sample rate, bit depth, encoding, channel count, and duration (small resampling slack is allowed).

## Tests

Generate a synthetic kit (mixed rates and bit depths, WAV and AIFF, nested folders, MIDI map, README, extra notes) and run the automated suite. The suite exports with **both** SoX and ffmpeg when they are installed, and checks all six variants plus byte-identical docs.

```bash
# from the repo root
python3 -m unittest discover -s tests -v

# build a trial kit you can inspect (writes wherever you point it)
python3 tests/generate_test_kit.py /tmp/synthetic-kit
./kit-export /tmp/synthetic-kit /tmp/kit-exports
```

Do not use `dist/`, `build/`, `out/`, or `target/` as output folder names inside this workspace if you want the tree kept.

## Product decisions

William approved these defaults: sloped TPDF for 16-bit, MIDI map and README at the kit root only (no per-variant copies), the folder names above, a zip per variant that also includes those docs, and WAV-only outputs (no AIFF exports).
