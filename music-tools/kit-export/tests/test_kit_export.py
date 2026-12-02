#!/usr/bin/env python3
"""Automated tests for the Dejavú sample-kit export pipeline."""
from __future__ import annotations

import hashlib
import json
import zipfile
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import kit_export  # noqa: E402
from tests.generate_test_kit import (  # noqa: E402
    EXPECTED_AUDIO_RELPATHS,
    EXPECTED_CHANNELS,
    MIDI_MAP_TEXT,
    README_TEXT,
    generate_test_kit,
)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def engine_available(name: str) -> bool:
    tools = kit_export.which_engine_tools()
    return kit_export.engine_available(name, tools)


class KitExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._scratch = tempfile.TemporaryDirectory(prefix="kit-export-tests-")
        cls.scratch = Path(cls._scratch.name)
        cls.kit = generate_test_kit(cls.scratch / "SyntheticKit")
        cls.readme_sha = sha256(cls.kit / "README.md")
        cls.midi_sha = sha256(cls.kit / "MIDI_Map.txt")
        cls.notes_sha = sha256(cls.kit / "notes.txt")
        # Sanity: fixture bytes match the constants.
        assert (cls.kit / "README.md").read_text(encoding="utf-8") == README_TEXT
        assert (cls.kit / "MIDI_Map.txt").read_text(encoding="utf-8") == MIDI_MAP_TEXT

    @classmethod
    def tearDownClass(cls) -> None:
        cls._scratch.cleanup()

    def _run(self, *argv: str) -> int:
        return kit_export.main(list(argv))

    def _assert_full_export(self, out_parent: Path, engine: str, kit_name: str = "SyntheticKit") -> Path:
        kit_root = out_parent / kit_name
        self.assertTrue(kit_root.is_dir(), f"missing kit root {kit_root}")

        # Docs at kit root (default placement).
        readme = kit_root / "README.md"
        midi = kit_root / "MIDI_Map.txt"
        notes = kit_root / "notes.txt"
        self.assertTrue(readme.is_file())
        self.assertTrue(midi.is_file())
        self.assertTrue(notes.is_file())
        self.assertEqual(readme.read_bytes(), (self.kit / "README.md").read_bytes())
        self.assertEqual(midi.read_bytes(), (self.kit / "MIDI_Map.txt").read_bytes())
        self.assertEqual(notes.read_bytes(), (self.kit / "notes.txt").read_bytes())
        self.assertEqual(sha256(readme), self.readme_sha)
        self.assertEqual(sha256(midi), self.midi_sha)
        self.assertEqual(sha256(notes), self.notes_sha)

        # Docs live at the kit root only — never copied into variant folders.
        for variant in kit_export.VARIANTS:
            vdir = kit_export.variant_dir(kit_root, kit_name, variant)
            self.assertFalse((vdir / "README.md").exists())
            self.assertFalse((vdir / "MIDI_Map.txt").exists())

        # Six deterministic zips, each with the variant folder plus MIDI map and README.
        zips = list(kit_root.glob(f"{kit_name}_WAV_*.zip"))
        self.assertEqual(len(zips), 6, f"expected 6 zips, got {[z.name for z in zips]}")
        expected_zip_names = {f"{kit_name}_{v.folder_suffix}.zip" for v in kit_export.VARIANTS}
        self.assertEqual({z.name for z in zips}, expected_zip_names)
        for variant in kit_export.VARIANTS:
            zpath = kit_export.variant_zip_path(kit_root, kit_name, variant)
            self.assertTrue(zpath.is_file(), f"missing {zpath.name}")
            with zipfile.ZipFile(zpath) as zf:
                names = set(zf.namelist())
                for rel in EXPECTED_AUDIO_RELPATHS:
                    self.assertIn(f"{kit_name}_{variant.folder_suffix}/{rel}", names)
                self.assertIn("README.md", names)
                self.assertIn("MIDI_Map.txt", names)
                self.assertEqual(zf.read("README.md"), (self.kit / "README.md").read_bytes())
                self.assertEqual(zf.read("MIDI_Map.txt"), (self.kit / "MIDI_Map.txt").read_bytes())
                # Other text stays at the kit root only, not inside the downloadable zip.
                self.assertNotIn("notes.txt", names)

        for variant in kit_export.VARIANTS:
            vdir = kit_export.variant_dir(kit_root, kit_name, variant)
            self.assertTrue(vdir.is_dir(), f"missing variant folder {vdir.name}")
            for rel in EXPECTED_AUDIO_RELPATHS:
                wav = vdir / rel
                self.assertTrue(wav.is_file(), f"missing {vdir.name}/{rel}")
                info = kit_export.probe(wav, engine)
                errs = kit_export.verify_variant(
                    info, variant, EXPECTED_CHANNELS[rel], src_duration=0.0
                )
                # verify_variant with duration 0 skips the duration check.
                self.assertEqual(errs, [], f"{vdir.name}/{rel}: {errs}")
                self.assertEqual(info.sample_rate, variant.rate)
                self.assertEqual(info.bit_depth, variant.bit_depth)
                self.assertEqual(info.encoding, variant.encoding)
                self.assertEqual(info.channels, EXPECTED_CHANNELS[rel])
                self.assertGreater(info.duration_sec, 0.05)

        manifest_path = kit_root / "manifest.json"
        self.assertTrue(manifest_path.is_file())
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["engine"], engine)
        self.assertEqual(manifest["kit_name"], kit_name)
        self.assertEqual(manifest["errors"], [])
        self.assertEqual(len(manifest["sources"]), 6)
        self.assertEqual(len(manifest["audio_outputs"]), 6 * 6)
        roles = {c["role"] for c in manifest["carried_through"]}
        self.assertEqual(roles, {"midi_map", "readme", "other_text"})
        by_role = {c["role"]: c for c in manifest["carried_through"]}
        self.assertEqual(by_role["midi_map"]["sha256"], self.midi_sha)
        self.assertEqual(by_role["readme"]["sha256"], self.readme_sha)
        self.assertEqual(by_role["other_text"]["sha256"], self.notes_sha)
        self.assertEqual(by_role["other_text"]["relpath"], "notes.txt")
        self.assertEqual(len(manifest["zips"]), 6)
        self.assertTrue(all(z.get("sha256") for z in manifest["zips"]))
        return kit_root

    @unittest.skipUnless(engine_available("sox"), "sox/soxi not available")
    def test_sox_full_export(self) -> None:
        out = self.scratch / "out-sox"
        rc = self._run("--engine", "sox", "--jobs", "2", str(self.kit), str(out))
        self.assertEqual(rc, 0)
        self._assert_full_export(out, "sox")

    @unittest.skipUnless(engine_available("ffmpeg"), "ffmpeg/ffprobe not available")
    def test_ffmpeg_full_export(self) -> None:
        out = self.scratch / "out-ffmpeg"
        rc = self._run("--engine", "ffmpeg", "--jobs", "2", str(self.kit), str(out))
        self.assertEqual(rc, 0)
        self._assert_full_export(out, "ffmpeg")

    def test_dry_run_writes_nothing(self) -> None:
        out = self.scratch / "out-dry"
        rc = self._run("--dry-run", str(self.kit), str(out))
        self.assertEqual(rc, 0)
        self.assertFalse(out.exists())

    def test_collision_fails(self) -> None:
        bad = self.scratch / "collision-kit"
        if bad.exists():
            shutil.rmtree(bad)
        shutil.copytree(self.kit, bad)
        # Same stem, different container, same folder.
        shutil.copy(bad / "Kicks" / "kick_01.wav", bad / "Kicks" / "kick_01.aif")
        out = self.scratch / "out-collision"
        rc = self._run(str(bad), str(out))
        self.assertEqual(rc, 1)
        self.assertFalse(out.exists() or any(out.rglob("*.wav") if out.exists() else []))

    def test_missing_input(self) -> None:
        rc = self._run(str(self.scratch / "does-not-exist"), str(self.scratch / "out-missing"))
        self.assertEqual(rc, 1)

    def test_no_audio_fails(self) -> None:
        empty = self.scratch / "empty-kit"
        empty.mkdir(exist_ok=True)
        (empty / "README.md").write_text("hi\n", encoding="utf-8")
        rc = self._run(str(empty), str(self.scratch / "out-empty"))
        self.assertEqual(rc, 1)

    def test_corrupt_wav_fails(self) -> None:
        bad = self.scratch / "corrupt-kit"
        if bad.exists():
            shutil.rmtree(bad)
        shutil.copytree(self.kit, bad)
        (bad / "Kicks" / "kick_01.wav").write_text("this is not a wav", encoding="utf-8")
        rc = self._run(str(bad), str(self.scratch / "out-corrupt"))
        self.assertEqual(rc, 1)

    def test_output_inside_input_refused(self) -> None:
        rc = self._run(str(self.kit), str(self.kit / "nested-out"))
        self.assertEqual(rc, 1)

    @unittest.skipUnless(engine_available("sox") or engine_available("ffmpeg"), "no converter")
    def test_idempotent_second_run(self) -> None:
        out = self.scratch / "out-idemp"
        rc1 = self._run("--jobs", "2", str(self.kit), str(out))
        self.assertEqual(rc1, 0)
        kit_root = out / "SyntheticKit"
        master = kit_root / "SyntheticKit_WAV_24bit_48kHz" / "Kicks" / "kick_01.wav"
        before = sha256(master)
        mtime = master.stat().st_mtime_ns
        rc2 = self._run("--jobs", "2", str(self.kit), str(out))
        self.assertEqual(rc2, 0)
        self.assertEqual(sha256(master), before)
        self.assertEqual(master.stat().st_mtime_ns, mtime)

    @unittest.skipUnless(engine_available("sox") or engine_available("ffmpeg"), "no converter")
    def test_force_overwrites(self) -> None:
        out = self.scratch / "out-force"
        rc1 = self._run("--jobs", "2", str(self.kit), str(out))
        self.assertEqual(rc1, 0)
        master = out / "SyntheticKit" / "SyntheticKit_WAV_24bit_48kHz" / "Kicks" / "kick_01.wav"
        mtime = master.stat().st_mtime_ns
        rc2 = self._run("--force", "--jobs", "2", str(self.kit), str(out))
        self.assertEqual(rc2, 0)
        self.assertGreaterEqual(master.stat().st_mtime_ns, mtime)
        info = kit_export.probe(master, "sox" if engine_available("sox") else "ffmpeg")
        self.assertEqual(info.sample_rate, 48000)
        self.assertEqual(info.bit_depth, 24)


    @unittest.skipUnless(engine_available("sox") or engine_available("ffmpeg"), "no converter")
    def test_custom_globs(self) -> None:
        kit = self.scratch / "glob-kit"
        if kit.exists():
            shutil.rmtree(kit)
        shutil.copytree(self.kit, kit)
        (kit / "README.md").unlink()
        (kit / "MIDI_Map.txt").unlink()
        (kit / "custom_map.midimap").write_text("map\n", encoding="utf-8")
        (kit / "ReadMe.please").write_text("hello from a custom readme\n", encoding="utf-8")
        out = self.scratch / "out-globs"
        rc = self._run(
            "--midi-map-glob",
            "*.midimap",
            "--readme-glob",
            "ReadMe.please",
            str(kit),
            str(out),
        )
        self.assertEqual(rc, 0)
        root = out / "glob-kit"
        self.assertEqual((root / "custom_map.midimap").read_text(encoding="utf-8"), "map\n")
        self.assertEqual((root / "ReadMe.please").read_text(encoding="utf-8"), "hello from a custom readme\n")


    def test_sloped_dither_commands(self) -> None:
        v16 = next(v for v in kit_export.VARIANTS if v.bit_depth == 16)
        v24 = next(v for v in kit_export.VARIANTS if v.bit_depth == 24 and not v.is_master)
        vfloat = next(v for v in kit_export.VARIANTS if v.encoding == "float")
        src, dest = Path("master.wav"), Path("out.wav")
        sox16 = kit_export.sox_convert_argv(src, dest, v16, from_master=True)
        self.assertEqual(sox16[sox16.index("dither"): sox16.index("dither") + 2], ["dither", "-s"])
        sox24 = kit_export.sox_convert_argv(src, dest, v24, from_master=True)
        self.assertNotIn("dither", sox24)
        soxfloat = kit_export.sox_convert_argv(src, dest, vfloat, from_master=True)
        self.assertNotIn("dither", soxfloat)

        ff16 = kit_export.ffmpeg_filter(v16, 48000, from_master=True)
        self.assertIsNotNone(ff16)
        self.assertIn("dither_method=triangular_hp", ff16)
        self.assertNotIn("dither_method=triangular:", ff16 + ":")
        ff24 = kit_export.ffmpeg_filter(v24, 48000, from_master=True)
        if ff24:
            self.assertNotIn("dither_method", ff24)
        ff48float = kit_export.ffmpeg_filter(
            next(v for v in kit_export.VARIANTS if v.encoding == "float" and v.rate == 48000),
            48000,
            from_master=True,
        )
        self.assertTrue(ff48float is None or "dither_method" not in ff48float)

    @unittest.skipUnless(engine_available("sox") or engine_available("ffmpeg"), "no converter")
    def test_no_zip_flag(self) -> None:
        out = self.scratch / "out-nozip"
        rc = self._run("--no-zip", "--jobs", "2", str(self.kit), str(out))
        self.assertEqual(rc, 0)
        kit_root = out / "SyntheticKit"
        self.assertTrue((kit_root / "README.md").is_file())
        self.assertEqual(list(kit_root.glob("*.zip")), [])
        manifest = json.loads((kit_root / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["zips"], [])

    @unittest.skipUnless(engine_available("sox") or engine_available("ffmpeg"), "no converter")
    def test_zips_are_deterministic(self) -> None:
        # Packaging is deterministic for the same member bytes. 16-bit WAVs
        # include sloped TPDF, so a forced reconvert would change those files
        # (and their zips); this test rebuilds zips from unchanged audio.
        out = self.scratch / "out-zipdet"
        rc1 = self._run("--jobs", "2", str(self.kit), str(out))
        self.assertEqual(rc1, 0)
        kit_root = out / "SyntheticKit"
        hashes = {p.name: sha256(p) for p in sorted(kit_root.glob("*.zip"))}
        self.assertEqual(len(hashes), 6)
        mtimes = {p.name: p.stat().st_mtime_ns for p in kit_root.glob("*.zip")}
        rc2 = self._run("--jobs", "2", str(self.kit), str(out))
        self.assertEqual(rc2, 0)
        for p in kit_root.glob("*.zip"):
            self.assertEqual(sha256(p), hashes[p.name])
            self.assertEqual(p.stat().st_mtime_ns, mtimes[p.name])
        # Delete zips and rerun without --force: audio is skipped, zips rebuilt.
        for p in kit_root.glob("*.zip"):
            p.unlink()
        rc3 = self._run("--jobs", "2", str(self.kit), str(out))
        self.assertEqual(rc3, 0)
        hashes3 = {p.name: sha256(p) for p in sorted(kit_root.glob("*.zip"))}
        self.assertEqual(hashes, hashes3)

    def test_build_deterministic_zip_unit(self) -> None:
        a = kit_export.build_deterministic_zip([("b.txt", b"bbb"), ("a.txt", b"aaa")])
        b = kit_export.build_deterministic_zip([("a.txt", b"aaa"), ("b.txt", b"bbb")])
        self.assertEqual(a, b)
        self.assertEqual(hashlib.sha256(a).hexdigest(), hashlib.sha256(b).hexdigest())

    def test_invalid_kit_name(self) -> None:
        rc = self._run("--kit-name", "foo/bar", str(self.kit), str(self.scratch / "out-badname"))
        self.assertEqual(rc, 2)

    def test_help(self) -> None:
        # argparse --help exits 0 via SystemExit.
        with self.assertRaises(SystemExit) as ctx:
            kit_export.main(["--help"])
        self.assertEqual(ctx.exception.code, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
