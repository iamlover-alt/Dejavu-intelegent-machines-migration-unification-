# kit-export

Repeatable sample-kit export for Dejavú Intelligent Machines music products (drum kits and samplers).

Shop: [https://dejavumarket.gumroad.com](https://dejavumarket.gumroad.com)

Given a folder of **24-bit / 44.1 kHz WAV** one-shots, a MIDI file (`.mid` or `.midi`), a text MIDI map, and a README, this tool:

1. Treats those 24-bit / 44.1 kHz WAVs as the **source of truth**. The 24-bit / 44.1 kHz WAV output is a **straight copy** of each source file (bit-identical) when the source is already that format.
2. Derives every other variant **directly from that same source file**, in one conversion. Outputs are not chained through another variant, and nothing is upsampled to invent a higher-resolution master.
3. Keeps **48 kHz** variants. They are **resampled from the 44.1 kHz source**. They are not a master. The manifest and this README label them that way.
4. Writes these variants (WAV and AIFF):
   - WAV 24-bit / 44.1 kHz (source copy when possible)
   - WAV 24-bit / 48 kHz (resampled)
   - WAV 16-bit / 44.1 kHz
   - WAV 16-bit / 48 kHz (resampled)
   - WAV 32-bit float / 44.1 kHz
   - WAV 32-bit float / 48 kHz (resampled)
   - AIFF 24-bit / 44.1 kHz
   - AIFF 24-bit / 48 kHz (resampled)
   - AIFF 16-bit / 44.1 kHz
   - AIFF 16-bit / 48 kHz (resampled)
   - AIFF-C 32-bit float / 44.1 kHz
   - AIFF-C 32-bit float / 48 kHz (resampled)
5. Copies the MIDI file(s), text MIDI map, and README to the **kit root**. A `LICENSE` file is copied if the kit has one; otherwise one is written from the README's license section, or as a shop notice when the README has no license wording. Other non-audio text is copied to the kit root only.
6. Writes one **deterministic zip per variant**. Audio files (sample subfolders kept) plus README, LICENSE, the MIDI map, and MIDI file(s) sit at the **zip root**. There is no variant folder and no kit folder inside the zip.
7. Writes `manifest.json` with format, rate, bit depth, the 48 kHz resample note, shop host, and SHA-256 of carried files. Every audio output is verified with `soxi` or `ffprobe`.

Python 3, standard library only. macOS and Linux. SoX is the preferred converter; ffmpeg is an automatic fallback.

This is a build-only tool: it writes a local folder tree. It does not publish, upload, or deploy anything.

## Shop

Sample kits are sold at **https://dejavumarket.gumroad.com**.

`SHOP_HOST` in `kit_export.py` is `dejavumarket.gumroad.com`. README and LICENSE in this folder use that URL. When a kit README or LICENSE contains a different Gumroad host, the copy written into the export is rewritten to this shop. Paths after the host are kept (`/l/product` stays). No other license terms are added.

## Requirements

- Python 3.10+ (tests run on 3.12 and 3.13)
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
# From this folder:
./kit-export <input_dir> <output_dir>

# Equivalent:
python3 kit_export.py <input_dir> <output_dir>
```

`<input_dir>` is the kit folder (24-bit/44.1 kHz WAVs, a MIDI file, MIDI map, README).
`<output_dir>` is the parent of the exported kit: the tool creates `<output_dir>/<KitName>/`.

```bash
./kit-export ./kits/VintageDrums ./exports
./kit-export --engine ffmpeg --jobs 4 --force ./kits/VintageDrums ./exports
./kit-export --dry-run --kit-name StudioKit ./kits/VintageDrums /tmp/kit-check
./kit-export --no-zip ./kits/VintageDrums ./exports
./kit-export --allow-no-midi ./kits/DraftKit ./exports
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
| `--allow-no-midi` | off | Export a kit that has no `.mid` or `.midi` file. Without this flag the tool exits non-zero. |
| `--midi-map-glob PATTERN` | `*midi*map*.txt`, `*midi*map*.text`, `*.midimap` | Repeatable. If present, **replaces** the defaults. Case-insensitive. This is the text map, not the MIDI file. |
| `--readme-glob PATTERN` | `README*` | Repeatable. If present, **replaces** the defaults. |
| `--manifest PATH` | `<output>/<KitName>/manifest.json` | Manifest location. |

Exit codes: `0` success (warnings are OK), `1` a missing MIDI file (unless `--allow-no-midi`), any conversion or validation error, `2` bad arguments, `130` interrupted.

The run is **idempotent**. A second run skips outputs that already exist and verify. A 24/44.1 WAV that is a source copy is skipped only when its bytes still match the source. Pass `--force` to rebuild. The tool refuses to write inside the input folder, and it fails clearly on missing converters, unreadable files, a MIDI file that is not a Standard MIDI file (no `MThd` header), and name collisions (for example `kick.wav` and `kick.aif` in the same folder, two MIDI files that would land on the same kit-root name, or two names that differ only by case).

## Input

- Audio: `.wav`, `.aif`, `.aiff` (any case), including nested folders such as `Kicks/` and `Snares/`. The storefront source is **24-bit PCM WAV at 44.1 kHz**. Other audio is still exported, one conversion per variant from that file, with a warning that the 24/44.1 WAV output cannot be a bit-identical copy.
- MIDI file: at least one `.mid` or `.midi` (any case) with a Standard MIDI `MThd` header. Nested MIDI files are copied to the kit root by basename. If none are present the export fails unless `--allow-no-midi` is set.
- Text MIDI map: files matching the MIDI-map globs (for example `MIDI_Map.txt`, `kit midimap.txt`, `drums.midimap`).
- README: files matching `README*` (for example `README`, `README.md`, `readme.txt`).
- LICENSE: `LICENSE`, `LICENSE.txt`, `LICENSE.md`, `LICENCE`, or `COPYING` (any case). If the kit has none, the tool writes `LICENSE` at the kit root.
- Other non-audio text (`.txt`, `.md`, `.csv`, `.sfz`, extensionless UTF-8 text, and similar) is copied unchanged to the kit root (relative path kept) and is **not** put in the zips.
- Hidden / junk files (`.git`, `.DS_Store`, `._*`, `Thumbs.db`) are ignored.

If no text MIDI map or README is found, the tool warns and continues. If no audio is found, or no MIDI file is found (without `--allow-no-midi`), it exits with an error.

## Output layout

On disk, each variant has its own folder. Zips do not repeat that folder.

```
<output_dir>/
  <KitName>/
    manifest.json
    README.md                         # kit root
    LICENSE                           # kit root; copied or generated
    MIDI_Map.txt
    Kit.mid                           # MIDI file(s) at the kit root
    notes.txt                         # other text, kit root only, not zipped
    <KitName>_WAV_24bit_44.1kHz/      # straight copy of 24/44.1 WAV sources
      Kicks/kick_01.wav
    <KitName>_WAV_24bit_48kHz/        # resampled from the 44.1 source, not a master
    <KitName>_WAV_16bit_44.1kHz/
    <KitName>_WAV_16bit_48kHz/
    <KitName>_WAV_32bitfloat_44.1kHz/
    <KitName>_WAV_32bitfloat_48kHz/
    <KitName>_AIFF_24bit_44.1kHz/
      Kicks/kick_01.aiff
    <KitName>_AIFF_24bit_48kHz/
    <KitName>_AIFF_16bit_44.1kHz/
    <KitName>_AIFF_16bit_48kHz/
    <KitName>_AIFF_32bitfloat_44.1kHz/   # AIFF-C float
    <KitName>_AIFF_32bitfloat_48kHz/     # AIFF-C float, resampled
    <KitName>_WAV_24bit_44.1kHz.zip
    … one zip per variant, including every AIFF variant
```

Each zip is flat. Sample subfolders stay, because those are the kit's own layout, not a variant wrapper:

```
VintageDrums_WAV_24bit_44.1kHz.zip
  Kicks/kick_01.wav
  Snares/snare_01.wav
  README.md
  LICENSE
  MIDI_Map.txt
  VintageDrums.mid
```

There is no `VintageDrums_WAV_24bit_44.1kHz/` directory inside the zip, and no extra kit folder around it. README, LICENSE, the text MIDI map, and MIDI files are at the zip root (their kit-root names). Other text such as session notes stays at the kit root only.

Zips use sorted member names, a fixed 1980-01-01 timestamp, and stable Unix attributes. A second run (without `--force`) skips a zip whose bytes would not change. A rebuild from unchanged audio is byte-identical. Pass `--no-zip` to skip them.

## Conversion and dither

- **Source, not a 48 kHz master.** The 24-bit / 44.1 kHz WAV is the source of truth. When a source file is already 24-bit PCM WAV at 44.1 kHz, that variant is a file copy. Every other variant is one SoX or ffmpeg conversion whose input is that source file.
- **48 kHz is a resample.** It is labeled in `manifest.json` (`resampled_from_44_1_source`, `rate_48khz_note`) and in this README. It is not a master.
- **No chained re-conversion.** 16-bit / 48 kHz is not "make 24/48, then dither". It is one conversion from the source: resample and sloped dither together. Same-rate 16-bit is dither only. Same-rate 24-bit or float is a format conversion only, with no dither and no rate change.
- **Resampling.** SoX uses `rate -v` (very high quality). ffmpeg uses the soxr resampler with `precision=28` and Chebyshev (`cheby=1`). Rate conversion is skipped when the source rate already matches.
- **No gain change.** The tool never normalizes, never applies `vol`, and never uses SoX `--guard` / `-G`. Channel count is preserved.
- **Dither.** Sloped triangular PDF (TPDF) dither is applied **only** when reducing to 16-bit PCM (WAV or AIFF):
  - SoX: global `--no-dither`, then the `dither -s` effect (sloped TPDF) on 16-bit outputs.
  - ffmpeg: `dither_method=triangular_hp` on the aresample filter, and only for 16-bit outputs.
  - No dither on 24-bit PCM or 32-bit float (SoX auto-dither is disabled with `--no-dither`).
- **AIFF PCM** is classic AIFF, big-endian (`pcm_s24be` / `pcm_s16be`), extension `.aiff`.
- **32-bit float AIFF is AIFF-C**, not classic AIFF. Classic AIFF cannot store float. SoX 14.4.2 warns that plain AIFF cannot encode floating-point PCM and silently writes 32-bit **integer** PCM if you ask for float in a `.aiff` file. This tool forces SoX `-t aifc` and ffmpeg `pcm_f32be`, writes the `.aiff` extension buyers expect, and fails the file if the probe is not 32-bit float. soxi's Precision line shows "25-bit" for that float data; that number is the mantissa width. Verification uses the sample encoding (32-bit floating point) and ffprobe's `pcm_f32be` codec, not the Precision line. Checked with SoX 14.4.2 and ffmpeg 6.1.1. Float WAV (`pcm_f32le`) is unchanged.
- **Clipping.** Converter messages that report clipped samples are surfaced as warnings, and a peak at or above 0 dBFS is warned. Warnings do not fail the run.
- **Verification.** Each written file is probed with `soxi` or `ffprobe` and checked for sample rate, bit depth, encoding, channel count, and duration (small resampling slack is allowed). A 24/44.1 copy is also checked byte-for-byte against the source.

## Tests

The synthetic kit is 24-bit / 44.1 kHz WAV (the storefront source), with a MIDI file at the kit root and another in a subfolder, a text MIDI map, a README, and an extra notes file. The suite exports with **both** SoX and ffmpeg when they are installed.

```bash
# from this folder (music-tools/kit-export)
python3 -m unittest discover -s tests -v

# build a trial kit you can inspect
python3 tests/generate_test_kit.py /tmp/synthetic-kit
./kit-export /tmp/synthetic-kit /tmp/kit-exports
```

Do not use `dist/`, `build/`, `out/`, or `target/` as output folder names inside this workspace if you want the tree kept.

## Decisions

- **48 kHz stays, and it is not a master.** It is a resample of the 24-bit / 44.1 kHz source, labeled in the manifest and here. The 24/44.1 WAV output is a straight copy of that source when the source is already a 24-bit / 44.1 kHz WAV.
- **32-bit float WAV stays.** 32-bit float AIFF is included as AIFF-C because both SoX (`-t aifc`) and ffmpeg (`pcm_f32be`) produce a file the other probe reads as 32-bit float. Classic AIFF float is not used, because SoX would silently write integer PCM.
- **Zip root, not a variant folder.** Each zip contains the audio (sample subfolders such as `Kicks/` kept) and README, LICENSE, the MIDI map, and MIDI files at the zip root. Sample subfolders are the kit's own organization. They are not a variant-inside-kit wrapper.
- **MIDI file required.** A missing `.mid` / `.midi` fails the kit unless `--allow-no-midi` is passed. The text MIDI map remains optional (a warning).
- **Shop host** is `dejavumarket.gumroad.com` (`https://dejavumarket.gumroad.com`). The tool does not add license terms beyond wording already in a kit README.
- **Sloped TPDF** for 16-bit PCM only, on WAV and AIFF. Docs that are not audio live at the kit root, not inside each variant folder.
