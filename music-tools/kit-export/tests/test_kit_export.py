#!/usr/bin/env python3
"""Automated tests for the Dejavú sample-kit export pipeline."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import kit_export  # noqa: E402
from tests.generate_test_kit import (  # noqa: E402
    EXPECTED_AUDIO_RELPATHS,
    EXPECTED_CHANNELS,
    EXPECTED_MIDI_ROOT_NAMES,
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


def _have_converter() -> bool:
    return engine_available("sox") or engine_available("ffmpeg")


class KitExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._scratch = tempfile.TemporaryDirectory(prefix="kit-export-tests-")
        cls.scratch = Path(cls._scratch.name)
        cls.kit = generate_test_kit(cls.scratch / "SyntheticKit")
        cls.readme_sha = sha256(cls.kit / "README.md")
        cls.midi_sha = sha256(cls.kit / "MIDI_Map.txt")
        cls.notes_sha = sha256(cls.kit / "notes.txt")
        cls.midi_root_sha = sha256(cls.kit / "SyntheticKit.mid")
        cls.midi_nested_sha = sha256(cls.kit / "extra" / "drums.mid")
        assert (cls.kit / "README.md").read_text(encoding="utf-8") == README_TEXT
        assert (cls.kit / "MIDI_Map.txt").read_text(encoding="utf-8") == MIDI_MAP_TEXT
        assert (cls.kit / "SyntheticKit.mid").read_bytes()[:4] == b"MThd"
        cls._shared: tuple[Path, str] | None = None

    @classmethod
    def tearDownClass(cls) -> None:
        cls._scratch.cleanup()

    def _run(self, *argv: str) -> int:
        return kit_export.main(list(argv))

    def _jobs(self) -> str:
        return str(max(2, os.cpu_count() or 2))

    def _sources_by_output_wav(self) -> dict[str, Path]:
        found: dict[str, Path] = {}
        for path in self.kit.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in {".wav", ".aif", ".aiff"}:
                continue
            rel = path.relative_to(self.kit).with_suffix(".wav").as_posix()
            found[rel] = path
        return found

    def _export_once(self) -> tuple[Path, str]:
        if self.__class__._shared is not None:
            return self.__class__._shared
        if not _have_converter():
            self.skipTest("no converter")
        engine = "sox" if engine_available("sox") else "ffmpeg"
        out = self.scratch / "out-shared"
        rc = self._run("--engine", engine, "--jobs", self._jobs(), str(self.kit), str(out))
        self.assertEqual(rc, 0)
        self.__class__._shared = (out, engine)
        return out, engine

    def _assert_shop_files(self) -> None:
        self.assertEqual(kit_export.SHOP_HOST, "dejavumarket.gumroad.com")
        self.assertEqual(kit_export.SHOP_URL, "https://dejavumarket.gumroad.com")
        for label, path in (
            ("README", ROOT / "README.md"),
            ("LICENSE", ROOT / "LICENSE"),
            ("kit_export.py", ROOT / "kit_export.py"),
        ):
            text = path.read_text(encoding="utf-8")
            hosts = set(re.findall(r"[a-z0-9.-]*gumroad\.com", text, flags=re.I))
            self.assertEqual(hosts, {"dejavumarket.gumroad.com"}, label)
            self.assertIn("https://dejavumarket.gumroad.com", text, label)

    def _assert_derived_from_24_44_1(self, kit_root: Path, engine: str, kit_name: str = "SyntheticKit") -> None:
        sources = self._sources_by_output_wav()
        self.assertEqual(set(sources), set(EXPECTED_AUDIO_RELPATHS))
        canonical = kit_export.variant_dir(
            kit_root,
            kit_name,
            next(v for v in kit_export.VARIANTS if v.is_source_format),
        )
        resampled = kit_root / f"{kit_name}_WAV_24bit_48kHz"
        for rel, src in sources.items():
            info = kit_export.probe(src, engine)
            self.assertEqual(info.sample_rate, 44100, rel)
            self.assertEqual(info.bit_depth, 24, rel)
            self.assertEqual(info.encoding, "pcm", rel)
            copied = canonical / rel
            self.assertEqual(copied.read_bytes(), src.read_bytes(), rel)
            other = resampled / rel
            self.assertNotEqual(other.read_bytes(), src.read_bytes(), rel)
            other_info = kit_export.probe(other, engine)
            self.assertEqual(other_info.sample_rate, 48000, rel)
            self.assertEqual(other_info.bit_depth, 24, rel)

        manifest = json.loads((kit_root / "manifest.json").read_text(encoding="utf-8"))
        self.assertIn("44.1", manifest["source_of_truth"])
        self.assertIn("not a master", manifest["rate_48khz_note"].lower())
        self.assertIn("resampled", manifest["rate_48khz_note"].lower())
        self.assertTrue(all(src["canonical_24_44_1_wav"] for src in manifest["sources"]))
        self.assertTrue(all(src["sample_rate"] == 44100 and src["bit_depth"] == 24 for src in manifest["sources"]))
        self.assertTrue(all(v["is_master"] is False for v in manifest["variants"]))
        for variant in manifest["variants"]:
            if variant["sample_rate"] == 48000:
                self.assertTrue(variant["resampled_from_44_1_source"])
                self.assertIn("not a master", variant["note"].lower())
                self.assertIn("resampled", variant["note"].lower())
            else:
                self.assertFalse(variant["resampled_from_44_1_source"])
        copies = [a for a in manifest["audio_outputs"] if a["variant"] == "WAV_24bit_44.1kHz"]
        self.assertEqual(len(copies), len(EXPECTED_AUDIO_RELPATHS))
        self.assertTrue(all(a["bit_identical_copy"] and a["derived_from"] == "source" and not a["resampled"] for a in copies))
        resampled_outs = [a for a in manifest["audio_outputs"] if a["sample_rate"] == 48000]
        self.assertTrue(resampled_outs)
        self.assertTrue(
            all(a["derived_from"] == "source" and a["resampled"] and not a["bit_identical_copy"] for a in resampled_outs)
        )

    def _assert_aiff(self, kit_root: Path, engine: str, kit_name: str = "SyntheticKit") -> None:
        aiff_variants = [v for v in kit_export.VARIANTS if v.container == "aiff"]
        self.assertGreaterEqual(len(aiff_variants), 4)
        for variant in aiff_variants:
            vdir = kit_export.variant_dir(kit_root, kit_name, variant)
            self.assertTrue(vdir.is_dir(), vdir.name)
            for rel in EXPECTED_AUDIO_RELPATHS:
                path = vdir / Path(rel).with_suffix(".aiff")
                self.assertTrue(path.is_file(), f"missing {path}")
                info = kit_export.probe(path, engine)
                self.assertEqual(info.sample_rate, variant.rate, path)
                self.assertEqual(info.bit_depth, variant.bit_depth, path)
                self.assertEqual(info.encoding, variant.encoding, path)
                self.assertEqual(info.channels, EXPECTED_CHANNELS[rel], path)

    def _assert_flat_zips(self, kit_root: Path, kit_name: str = "SyntheticKit") -> None:
        zips = list(kit_root.glob("*.zip"))
        self.assertEqual(len(zips), len(kit_export.VARIANTS))
        docs = ["README.md", "LICENSE", "MIDI_Map.txt", *EXPECTED_MIDI_ROOT_NAMES]
        for variant in kit_export.VARIANTS:
            zpath = kit_export.variant_zip_path(kit_root, kit_name, variant)
            with zipfile.ZipFile(zpath) as zf:
                names = zf.namelist()
                self.assertEqual(names, sorted(names), zpath.name)
                self.assertFalse(any(n.endswith("/") for n in names))
                for name in names:
                    self.assertNotIn(variant.key, name)
                    self.assertFalse(name.split("/")[0].startswith(f"{kit_name}_"))
                for rel in EXPECTED_AUDIO_RELPATHS:
                    member = Path(rel).with_suffix(variant.extension).as_posix()
                    self.assertIn(member, names)
                    self.assertFalse(member.startswith(f"{kit_name}_"))
                for doc in docs:
                    self.assertIn(doc, names)
                    self.assertNotIn("/", doc)
                self.assertNotIn("notes.txt", names)
                self.assertNotIn("extra/drums.mid", names)
                self.assertEqual(len(names), len(EXPECTED_AUDIO_RELPATHS) + len(docs))
                self.assertEqual(zf.read("README.md"), (self.kit / "README.md").read_bytes())
                self.assertEqual(zf.read("MIDI_Map.txt"), (self.kit / "MIDI_Map.txt").read_bytes())
                self.assertEqual(zf.read("SyntheticKit.mid"), (self.kit / "SyntheticKit.mid").read_bytes())
                self.assertEqual(zf.read("drums.mid"), (self.kit / "extra" / "drums.mid").read_bytes())
                self.assertEqual(zf.read("LICENSE"), (kit_root / "LICENSE").read_bytes())
                license_text = zf.read("LICENSE").decode("utf-8")
                self.assertIn("https://dejavumarket.gumroad.com", license_text)
                self.assertIn("does not add license terms", license_text)

    def _assert_full_export(self, out_parent: Path, engine: str, kit_name: str = "SyntheticKit") -> Path:
        kit_root = out_parent / kit_name
        self.assertTrue(kit_root.is_dir(), f"missing kit root {kit_root}")

        readme = kit_root / "README.md"
        midi = kit_root / "MIDI_Map.txt"
        notes = kit_root / "notes.txt"
        self.assertEqual(readme.read_bytes(), (self.kit / "README.md").read_bytes())
        self.assertEqual(midi.read_bytes(), (self.kit / "MIDI_Map.txt").read_bytes())
        self.assertEqual(notes.read_bytes(), (self.kit / "notes.txt").read_bytes())
        self.assertEqual(sha256(readme), self.readme_sha)
        self.assertEqual(sha256(midi), self.midi_sha)
        self.assertEqual(sha256(notes), self.notes_sha)
        self.assertEqual((kit_root / "SyntheticKit.mid").read_bytes(), (self.kit / "SyntheticKit.mid").read_bytes())
        self.assertEqual((kit_root / "drums.mid").read_bytes(), (self.kit / "extra" / "drums.mid").read_bytes())
        self.assertFalse((kit_root / "extra").exists())
        license_text = (kit_root / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("https://dejavumarket.gumroad.com", license_text)
        self.assertIn("does not add license terms", license_text)

        for variant in kit_export.VARIANTS:
            vdir = kit_export.variant_dir(kit_root, kit_name, variant)
            self.assertFalse((vdir / "README.md").exists())
            self.assertFalse((vdir / "MIDI_Map.txt").exists())
            self.assertFalse((vdir / "LICENSE").exists())
            self.assertEqual(list(vdir.rglob("*.mid")), [])
            self.assertEqual(list(vdir.rglob("*.midi")), [])

        self._assert_flat_zips(kit_root, kit_name)
        self._assert_aiff(kit_root, engine, kit_name)
        self._assert_derived_from_24_44_1(kit_root, engine, kit_name)

        for variant in kit_export.VARIANTS:
            vdir = kit_export.variant_dir(kit_root, kit_name, variant)
            self.assertTrue(vdir.is_dir(), f"missing variant folder {vdir.name}")
            for rel in EXPECTED_AUDIO_RELPATHS:
                audio = vdir / Path(rel).with_suffix(variant.extension)
                self.assertTrue(audio.is_file(), f"missing {vdir.name}/{audio.name}")
                self.assertEqual(audio.suffix, variant.extension)
                info = kit_export.probe(audio, engine)
                errs = kit_export.verify_variant(
                    info, variant, EXPECTED_CHANNELS[rel], src_duration=0.0
                )
                self.assertEqual(errs, [], f"{vdir.name}/{rel}: {errs}")
                self.assertEqual(info.sample_rate, variant.rate)
                self.assertEqual(info.bit_depth, variant.bit_depth)
                self.assertEqual(info.encoding, variant.encoding)
                self.assertEqual(info.channels, EXPECTED_CHANNELS[rel])
                self.assertGreater(info.duration_sec, 0.05)

        manifest = json.loads((kit_root / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["engine"], engine)
        self.assertEqual(manifest["kit_name"], kit_name)
        self.assertEqual(manifest["errors"], [])
        self.assertEqual(manifest["shop_host"], "dejavumarket.gumroad.com")
        self.assertEqual(manifest["shop_url"], "https://dejavumarket.gumroad.com")
        self.assertEqual(len(manifest["sources"]), 6)
        self.assertEqual(len(manifest["audio_outputs"]), 6 * len(kit_export.VARIANTS))
        self.assertEqual(len(manifest["zips"]), len(kit_export.VARIANTS))
        self.assertTrue(all(z.get("sha256") and z.get("layout") == "zip-root" for z in manifest["zips"]))
        by_role: dict[str, list[dict]] = {}
        for item in manifest["carried_through"]:
            by_role.setdefault(item["role"], []).append(item)
        self.assertEqual(set(by_role), {"midi_map", "readme", "other_text", "midi_file", "license"})
        self.assertEqual(by_role["midi_map"][0]["sha256"], self.midi_sha)
        self.assertEqual(by_role["readme"][0]["sha256"], self.readme_sha)
        self.assertFalse(by_role["readme"][0]["shop_host_rewritten"])
        self.assertEqual(by_role["other_text"][0]["sha256"], self.notes_sha)
        self.assertEqual(by_role["other_text"][0]["relpath"], "notes.txt")
        self.assertEqual(
            sorted(item["relpath"] for item in by_role["midi_file"]),
            EXPECTED_MIDI_ROOT_NAMES,
        )
        self.assertEqual(
            sorted(item["source_relpath"] for item in by_role["midi_file"]),
            ["SyntheticKit.mid", "extra/drums.mid"],
        )
        self.assertTrue(by_role["license"][0]["generated"])
        self.assertEqual(by_role["license"][0]["relpath"], "LICENSE")
        self.assertIn("AIFF-C", manifest["float_aiff_note"])
        return kit_root

    @unittest.skipUnless(engine_available("sox"), "sox/soxi not available")
    def test_sox_full_export(self) -> None:
        out = self.scratch / "out-sox"
        rc = self._run("--engine", "sox", "--jobs", self._jobs(), str(self.kit), str(out))
        self.assertEqual(rc, 0)
        self._assert_full_export(out, "sox")

    @unittest.skipUnless(engine_available("ffmpeg"), "ffmpeg/ffprobe not available")
    def test_ffmpeg_full_export(self) -> None:
        out = self.scratch / "out-ffmpeg"
        rc = self._run("--engine", "ffmpeg", "--jobs", self._jobs(), str(self.kit), str(out))
        self.assertEqual(rc, 0)
        self._assert_full_export(out, "ffmpeg")

    @unittest.skipUnless(_have_converter(), "no converter")
    def test_aiff_bit_depth_and_rate(self) -> None:
        out, engine = self._export_once()
        self._assert_aiff(out / "SyntheticKit", engine)

    @unittest.skipUnless(_have_converter(), "no converter")
    def test_flat_zip_layout(self) -> None:
        out, _engine = self._export_once()
        self._assert_flat_zips(out / "SyntheticKit")

    @unittest.skipUnless(_have_converter(), "no converter")
    def test_derives_from_24_44_1_source(self) -> None:
        out, engine = self._export_once()
        self._assert_derived_from_24_44_1(out / "SyntheticKit", engine)

    def test_shop_host_string(self) -> None:
        self._assert_shop_files()
        kept = "Buy https://dejavumarket.gumroad.com/l/kit today"
        self.assertEqual(kit_export.rewrite_shop_hosts(kept), kept)
        rewritten = kit_export.rewrite_shop_hosts(
            "https://other.gumroad.com/l/kit and http://dejavu.gumroad.com/x and bare old.gumroad.com"
        )
        self.assertIn("https://dejavumarket.gumroad.com/l/kit", rewritten)
        self.assertIn("https://dejavumarket.gumroad.com/x", rewritten)
        self.assertIn("dejavumarket.gumroad.com", rewritten)
        self.assertNotIn("other.gumroad.com", rewritten)
        self.assertNotIn("dejavu.gumroad.com", rewritten)
        self.assertNotIn("old.gumroad.com", rewritten)
        hosts = set(re.findall(r"[a-z0-9.-]*gumroad\.com", rewritten, flags=re.I))
        self.assertEqual(hosts, {"dejavumarket.gumroad.com"})

        fallback, from_readme = kit_export.default_license_text(None)
        self.assertFalse(from_readme)
        self.assertIn("https://dejavumarket.gumroad.com", fallback)
        self.assertIn("does not add license terms", fallback)
        self.assertNotIn("all rights reserved", fallback.lower())

        src = (
            "# Kit\n\n"
            "## License\n\n"
            "Personal copy for the buyer.\n"
            "See https://old.gumroad.com/l/kit.\n\n"
            "## Other\n\n"
            "Nope.\n"
        )
        text, from_readme = kit_export.default_license_text(src)
        self.assertTrue(from_readme)
        self.assertIn("Personal copy for the buyer.", text)
        self.assertIn("https://dejavumarket.gumroad.com/l/kit", text)
        self.assertNotIn("old.gumroad.com", text)
        self.assertNotIn("Nope.", text)

    @unittest.skipUnless(_have_converter(), "no converter")
    def test_shop_host_in_exported_kit(self) -> None:
        out, _engine = self._export_once()
        kit_root = out / "SyntheticKit"
        text = (kit_root / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("https://dejavumarket.gumroad.com", text)
        manifest = json.loads((kit_root / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["shop_host"], "dejavumarket.gumroad.com")
        self.assertEqual(manifest["shop_url"], "https://dejavumarket.gumroad.com")

    def test_copy_rewrites_shop_host(self) -> None:
        folder = self.scratch / "rewrite-src"
        folder.mkdir()
        readme = folder / "README.md"
        readme.write_text("See https://other.gumroad.com/l/abc\n", encoding="utf-8")
        item = kit_export.CarryFile(
            src=readme,
            rel=Path("README.md"),
            role="readme",
            sha256=sha256(readme),
            size=readme.stat().st_size,
        )
        dest_root = self.scratch / "rewrite-out"
        placed = kit_export.copy_carried([item], dest_root, force=False, dry_run=False)
        text = (dest_root / "README.md").read_text(encoding="utf-8")
        self.assertEqual(text, "See https://dejavumarket.gumroad.com/l/abc\n")
        self.assertTrue(placed[0].shop_host_rewritten)
        # Unchanged README stays byte-identical, including the original bytes.
        plain = folder / "plain.md"
        plain.write_bytes(README_TEXT.encode("utf-8"))
        plain_item = kit_export.CarryFile(
            src=plain,
            rel=Path("README.md"),
            role="readme",
            sha256=sha256(plain),
            size=plain.stat().st_size,
        )
        plain_root = self.scratch / "rewrite-plain"
        kit_export.copy_carried([plain_item], plain_root, force=False, dry_run=False)
        self.assertEqual((plain_root / "README.md").read_bytes(), README_TEXT.encode("utf-8"))

    def test_48k_is_labeled_resample_not_master(self) -> None:
        self.assertTrue(any(v.rate == 48000 for v in kit_export.VARIANTS))
        self.assertFalse(any(getattr(v, "is_master", False) for v in kit_export.VARIANTS))
        for variant in kit_export.VARIANTS:
            if variant.rate == 48000:
                note = kit_export.variant_note(variant).lower()
                self.assertIn("resampled", note)
                self.assertIn("44.1", note)
                self.assertIn("not a master", note)
        text = (ROOT / "README.md").read_text(encoding="utf-8").lower()
        self.assertIn("not a master", text)
        self.assertIn("resampled", text)
        self.assertIn("aiff-c", text)

    def test_source_format_is_24_44_1_wav(self) -> None:
        src = [v for v in kit_export.VARIANTS if v.is_source_format]
        self.assertEqual(len(src), 1)
        variant = src[0]
        self.assertEqual((variant.container, variant.encoding, variant.bit_depth, variant.rate), ("wav", "pcm", 24, 44100))

    def test_aiff_variant_matrix(self) -> None:
        aiff = [v for v in kit_export.VARIANTS if v.container == "aiff"]
        pcm = sorted((v.bit_depth, v.rate) for v in aiff if v.encoding == "pcm")
        self.assertEqual(pcm, sorted([(24, 44100), (24, 48000), (16, 44100), (16, 48000)]))
        floats = [v for v in aiff if v.encoding == "float"]
        self.assertIn("AIFF-C", kit_export.FLOAT_AIFF_NOTE)
        self.assertIn("SoX", kit_export.FLOAT_AIFF_NOTE)
        if kit_export.FLOAT_AIFF_INCLUDED:
            self.assertEqual(sorted((v.bit_depth, v.rate) for v in floats), [(32, 44100), (32, 48000)])
        else:
            self.assertEqual(floats, [])

    def test_conversions_read_the_source_not_another_variant(self) -> None:
        src = Path("Kicks/kick.wav")
        v16_48 = next(v for v in kit_export.VARIANTS if v.key == "WAV_16bit_48kHz")
        sox = kit_export.sox_convert_argv(src, Path("out.wav"), v16_48, 44100)
        self.assertEqual(sox[2], str(src))
        self.assertEqual(sox[sox.index("dither"): sox.index("dither") + 2], ["dither", "-s"])
        self.assertIn("48000", sox)
        ff = kit_export.ffmpeg_convert_argv(src, Path("out.wav"), v16_48, 44100)
        self.assertEqual(ff[ff.index("-i") + 1], str(src))
        joined = " ".join(ff)
        self.assertIn("osr=48000", joined)
        self.assertIn("dither_method=triangular_hp", joined)
        self.assertNotIn("dither_method=triangular:", joined + ":")

        v16_44 = next(v for v in kit_export.VARIANTS if v.key == "AIFF_16bit_44.1kHz")
        sox16 = kit_export.sox_convert_argv(src, Path("out.aiff"), v16_44, 44100)
        self.assertIn("dither", sox16)
        self.assertNotIn("rate", sox16)
        self.assertNotIn("-t", sox16)
        ff16 = kit_export.ffmpeg_filter(v16_44, 44100)
        self.assertIsNotNone(ff16)
        assert ff16 is not None
        self.assertIn("dither_method=triangular_hp", ff16)
        self.assertNotIn("osr=", ff16)

        v24_44 = next(v for v in kit_export.VARIANTS if v.key == "WAV_24bit_44.1kHz")
        sox24 = kit_export.sox_convert_argv(src, Path("out.wav"), v24_44, 44100)
        self.assertNotIn("dither", sox24)
        self.assertNotIn("rate", sox24)
        self.assertIsNone(kit_export.ffmpeg_filter(v24_44, 44100))

        vfloat = next(v for v in kit_export.VARIANTS if v.key == "AIFF_32bitfloat_48kHz")
        sox_f = kit_export.sox_convert_argv(src, Path("out.aiff"), vfloat, 44100)
        self.assertEqual(sox_f[sox_f.index("-t") + 1], "aifc")
        self.assertNotIn("dither", sox_f)
        self.assertIn("48000", sox_f)
        self.assertEqual(sox_f[2], str(src))
        ff_f = kit_export.ffmpeg_convert_argv(src, Path("out.aiff"), vfloat, 44100)
        self.assertIn("pcm_f32be", ff_f)
        self.assertNotIn("dither_method", " ".join(ff_f))

        info = kit_export.AudioInfo("a.wav", 44100, 1, 24, "pcm", 0.2)
        source = kit_export.SourceFile(Path("a.wav"), Path("a.wav"))
        self.assertTrue(kit_export.variant_uses_source_copy(v24_44, info, source))
        self.assertFalse(kit_export.variant_uses_source_copy(v16_48, info, source))
        info16 = kit_export.AudioInfo("a.wav", 44100, 1, 16, "pcm", 0.2)
        self.assertFalse(kit_export.variant_uses_source_copy(v24_44, info16, source))
        aiff_source = kit_export.SourceFile(Path("a.aiff"), Path("a.aiff"))
        self.assertFalse(kit_export.variant_uses_source_copy(v24_44, info, aiff_source))

    def test_dry_run_writes_nothing(self) -> None:
        out = self.scratch / "out-dry"
        rc = self._run("--dry-run", str(self.kit), str(out))
        self.assertEqual(rc, 0)
        self.assertFalse(out.exists())

    def test_missing_midi_fails(self) -> None:
        bad = self.scratch / "no-midi-kit"
        if bad.exists():
            shutil.rmtree(bad)
        shutil.copytree(self.kit, bad)
        for path in bad.rglob("*"):
            if path.is_file() and path.suffix.lower() in {".mid", ".midi"}:
                path.unlink()
        err = io.StringIO()
        out = self.scratch / "out-nomidi"
        with contextlib.redirect_stderr(err):
            rc_dry = self._run("--dry-run", str(bad), str(out))
        self.assertEqual(rc_dry, 1)
        self.assertFalse(out.exists())
        self.assertIn("MIDI", err.getvalue())
        self.assertIn("--allow-no-midi", err.getvalue())
        err2 = io.StringIO()
        with contextlib.redirect_stderr(err2):
            rc = self._run(str(bad), str(out))
        self.assertEqual(rc, 1)
        self.assertFalse(out.exists())
        self.assertIn("MIDI", err2.getvalue())

    @unittest.skipUnless(_have_converter(), "no converter")
    def test_allow_no_midi(self) -> None:
        bad = self.scratch / "allow-no-midi-kit"
        if bad.exists():
            shutil.rmtree(bad)
        shutil.copytree(self.kit, bad)
        for path in list(bad.rglob("*")):
            if path.is_file() and path.suffix.lower() in {".mid", ".midi"}:
                path.unlink()
        out = self.scratch / "out-allow-midi"
        rc = self._run("--allow-no-midi", "--jobs", self._jobs(), str(bad), str(out))
        self.assertEqual(rc, 0)
        kit_root = out / "allow-no-midi-kit"
        self.assertTrue((kit_root / "LICENSE").is_file())
        self.assertEqual(list(kit_root.glob("*.mid")), [])
        zips = list(kit_root.glob("*.zip"))
        self.assertEqual(len(zips), len(kit_export.VARIANTS))
        with zipfile.ZipFile(zips[0]) as zf:
            names = zf.namelist()
            self.assertTrue(any(n.lower().endswith(".aiff") or n.lower().endswith(".wav") for n in names))
            self.assertFalse(any(n.lower().endswith((".mid", ".midi")) for n in names))
            self.assertIn("LICENSE", names)
            self.assertIn("README.md", names)

    def test_invalid_midi_header_fails(self) -> None:
        bad = self.scratch / "bad-midi-kit"
        if bad.exists():
            shutil.rmtree(bad)
        shutil.copytree(self.kit, bad)
        (bad / "SyntheticKit.mid").write_bytes(b"not a midi file")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = self._run(str(bad), str(self.scratch / "out-bad-midi"))
        self.assertEqual(rc, 1)
        self.assertIn("MThd", err.getvalue())

    def test_midi_basename_collision(self) -> None:
        bad = self.scratch / "midi-collide"
        if bad.exists():
            shutil.rmtree(bad)
        shutil.copytree(self.kit, bad)
        nested = bad / "nested"
        nested.mkdir()
        shutil.copy(bad / "SyntheticKit.mid", nested / "SyntheticKit.mid")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = self._run(str(bad), str(self.scratch / "out-midi-collide"))
        self.assertEqual(rc, 1)
        self.assertIn("collision", err.getvalue().lower())

    def test_collision_fails(self) -> None:
        bad = self.scratch / "collision-kit"
        if bad.exists():
            shutil.rmtree(bad)
        shutil.copytree(self.kit, bad)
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

    @unittest.skipUnless(_have_converter(), "no converter")
    def test_idempotent_second_run(self) -> None:
        out = self.scratch / "out-idemp"
        rc1 = self._run("--jobs", self._jobs(), str(self.kit), str(out))
        self.assertEqual(rc1, 0)
        copied = out / "SyntheticKit" / "SyntheticKit_WAV_24bit_44.1kHz" / "Kicks" / "kick_01.wav"
        self.assertEqual(copied.read_bytes(), (self.kit / "Kicks" / "kick_01.wav").read_bytes())
        before = sha256(copied)
        mtime = copied.stat().st_mtime_ns
        rc2 = self._run("--jobs", self._jobs(), str(self.kit), str(out))
        self.assertEqual(rc2, 0)
        self.assertEqual(sha256(copied), before)
        self.assertEqual(copied.stat().st_mtime_ns, mtime)

    @unittest.skipUnless(_have_converter(), "no converter")
    def test_force_overwrites(self) -> None:
        out = self.scratch / "out-force"
        rc1 = self._run("--jobs", self._jobs(), str(self.kit), str(out))
        self.assertEqual(rc1, 0)
        copied = out / "SyntheticKit" / "SyntheticKit_WAV_24bit_44.1kHz" / "Kicks" / "kick_01.wav"
        mtime = copied.stat().st_mtime_ns
        rc2 = self._run("--force", "--jobs", self._jobs(), str(self.kit), str(out))
        self.assertEqual(rc2, 0)
        self.assertGreaterEqual(copied.stat().st_mtime_ns, mtime)
        engine = "sox" if engine_available("sox") else "ffmpeg"
        info = kit_export.probe(copied, engine)
        self.assertEqual(info.sample_rate, 44100)
        self.assertEqual(info.bit_depth, 24)
        resampled = out / "SyntheticKit" / "SyntheticKit_WAV_24bit_48kHz" / "Kicks" / "kick_01.wav"
        info48 = kit_export.probe(resampled, engine)
        self.assertEqual(info48.sample_rate, 48000)
        self.assertEqual(info48.bit_depth, 24)

    @unittest.skipUnless(_have_converter(), "no converter")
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
            "--jobs",
            self._jobs(),
            str(kit),
            str(out),
        )
        self.assertEqual(rc, 0)
        root = out / "glob-kit"
        self.assertEqual((root / "custom_map.midimap").read_text(encoding="utf-8"), "map\n")
        self.assertEqual((root / "ReadMe.please").read_text(encoding="utf-8"), "hello from a custom readme\n")
        self.assertTrue((root / "SyntheticKit.mid").is_file())

    def test_sloped_dither_commands(self) -> None:
        v16 = next(v for v in kit_export.VARIANTS if v.key == "WAV_16bit_48kHz")
        v24 = next(v for v in kit_export.VARIANTS if v.key == "WAV_24bit_48kHz")
        vfloat = next(v for v in kit_export.VARIANTS if v.key == "WAV_32bitfloat_48kHz")
        src, dest = Path("source.wav"), Path("out.wav")
        sox16 = kit_export.sox_convert_argv(src, dest, v16, 44100)
        self.assertEqual(sox16[sox16.index("dither"): sox16.index("dither") + 2], ["dither", "-s"])
        sox24 = kit_export.sox_convert_argv(src, dest, v24, 44100)
        self.assertNotIn("dither", sox24)
        soxfloat = kit_export.sox_convert_argv(src, dest, vfloat, 44100)
        self.assertNotIn("dither", soxfloat)

        ff16 = kit_export.ffmpeg_filter(v16, 44100)
        self.assertIsNotNone(ff16)
        assert ff16 is not None
        self.assertIn("dither_method=triangular_hp", ff16)
        self.assertNotIn("dither_method=triangular:", ff16 + ":")
        ff24 = kit_export.ffmpeg_filter(v24, 44100)
        self.assertIsNotNone(ff24)
        assert ff24 is not None
        self.assertNotIn("dither_method", ff24)
        self.assertIn("osr=48000", ff24)
        ff_float = kit_export.ffmpeg_filter(vfloat, 44100)
        self.assertIsNotNone(ff_float)
        assert ff_float is not None
        self.assertNotIn("dither_method", ff_float)

    @unittest.skipUnless(_have_converter(), "no converter")
    def test_no_zip_flag(self) -> None:
        out = self.scratch / "out-nozip"
        rc = self._run("--no-zip", "--jobs", self._jobs(), str(self.kit), str(out))
        self.assertEqual(rc, 0)
        kit_root = out / "SyntheticKit"
        self.assertTrue((kit_root / "README.md").is_file())
        self.assertTrue((kit_root / "LICENSE").is_file())
        self.assertTrue((kit_root / "SyntheticKit.mid").is_file())
        self.assertIn("dejavumarket.gumroad.com", (kit_root / "LICENSE").read_text(encoding="utf-8"))
        self.assertEqual(list(kit_root.glob("*.zip")), [])
        manifest = json.loads((kit_root / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["zips"], [])

    @unittest.skipUnless(_have_converter(), "no converter")
    def test_zips_are_deterministic(self) -> None:
        # Packaging is deterministic for the same member bytes. 16-bit files
        # include sloped TPDF, so a forced reconvert can change those files
        # (and their zips); this test rebuilds zips from unchanged audio.
        out = self.scratch / "out-zipdet"
        rc1 = self._run("--jobs", self._jobs(), str(self.kit), str(out))
        self.assertEqual(rc1, 0)
        kit_root = out / "SyntheticKit"
        hashes = {p.name: sha256(p) for p in sorted(kit_root.glob("*.zip"))}
        self.assertEqual(len(hashes), len(kit_export.VARIANTS))
        mtimes = {p.name: p.stat().st_mtime_ns for p in kit_root.glob("*.zip")}
        rc2 = self._run("--jobs", self._jobs(), str(self.kit), str(out))
        self.assertEqual(rc2, 0)
        for path in kit_root.glob("*.zip"):
            self.assertEqual(sha256(path), hashes[path.name])
            self.assertEqual(path.stat().st_mtime_ns, mtimes[path.name])
        for path in kit_root.glob("*.zip"):
            path.unlink()
        rc3 = self._run("--jobs", self._jobs(), str(self.kit), str(out))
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
        with self.assertRaises(SystemExit) as ctx:
            kit_export.main(["--help"])
        self.assertEqual(ctx.exception.code, 0)

    def test_readme_documents_storefront_rules(self) -> None:
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--allow-no-midi", text)
        self.assertIn("zip root", text.lower())
        self.assertIn("AIFF-C", text)
        self.assertIn("24-bit", text)
        self.assertIn("44.1", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
