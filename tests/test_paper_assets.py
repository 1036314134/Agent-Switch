"""Exercise paper takeover protections on temporary, synthetic files."""
import hashlib
import os
from pathlib import Path
import tempfile
import unittest

from agent_switch.paper_assets import (
    asset_digests, evidence_digests, existing_manuscript, manuscript_digest, preserve_original,
)


class PaperAssetsTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[1] / ".test-tmp"
        scratch.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name) / "论文 仓库"
        self.main = self.ws / "existing" / "主稿.tex"
        self.main.parent.mkdir(parents=True)
        self.original = "首行\r\nsecond line\n".encode("utf-8-sig")
        self.main.write_bytes(self.original)
        self.run = self.ws / "working" / "pipelines" / "run1"

    def test_nested_manuscript_and_exclusive_byte_exact_snapshot(self):
        self.assertEqual(existing_manuscript(self.ws, r"existing\主稿.tex", ".tex"), self.main)
        path, digest = preserve_original(self.main, self.ws, self.run)
        self.assertEqual(Path(path), self.run / "original" / self.main.name)
        self.assertEqual(digest, hashlib.sha256(self.original).hexdigest())
        self.main.write_text("changed", encoding="utf-8")
        self.assertNotEqual(manuscript_digest(self.ws, self.main), digest)
        self.assertEqual(manuscript_digest(self.ws, Path(path)), digest)
        with self.assertRaisesRegex(ValueError, "覆盖"):
            preserve_original(self.main, self.ws, self.run)
        self.assertEqual(Path(path).read_bytes(), self.original)
        with self.assertRaises(ValueError):
            existing_manuscript(self.ws, str(Path(path).relative_to(self.ws)), ".tex")

    def test_rejects_invalid_paths_formats_and_nontext_at_start_and_reread(self):
        md = self.ws / "main.md"
        md.write_bytes(b"# Draft")
        self.assertEqual(existing_manuscript(self.ws, "main.md", ".md"), md)
        for name in (None, "", "  ", str(md), "../main.md", r"existing\..\main.md", r"D:main.md",
                     r"\\host\share\file.md", "main.md/", "main.md:stream.md", "AUX.md", "hidden./main.md",
                     ".git/main.md", "miss.md", "existing/主稿.tex", "file\0.md"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                existing_manuscript(self.ws, name, ".md")
        for data in (b"", b"\xef\xbb\xbf \t\n", b"bin\0ary", b"\x01\x02", b"\xff\xff"):
            md.write_bytes(data)
            with self.subTest(data=data), self.assertRaises(ValueError):
                existing_manuscript(self.ws, "main.md", ".md")
            with self.assertRaises(ValueError):
                manuscript_digest(self.ws, md)

    def test_figures_hash_current_bytes_and_exclude_compiled_paper(self):
        self.assertEqual(asset_digests(self.ws, self.main, []), {})
        fig = self.main.parent / "one.PDF"
        fig.write_bytes(b"version 1")
        self.main.with_suffix(".pdf").write_bytes(b"compiled manuscript")
        figures = [r"existing\one.PDF"]
        before = asset_digests(self.ws, self.main, figures)
        self.assertEqual(before, {"existing/one.PDF": hashlib.sha256(b"version 1").hexdigest()})
        fig.write_bytes(b"version 2")
        self.assertNotEqual(asset_digests(self.ws, self.main, figures), before)
        fig.write_bytes(b"")
        for names in (None, "fig.png", [None], ["../a.svg"], ["existing/主稿.tex"],
                      ["existing/主稿.pdf"], ["missing.svg"], figures):
            with self.subTest(names=names), self.assertRaises(ValueError):
                asset_digests(self.ws, self.main, names)

    def test_only_real_evidence_within_code_workspace(self):
        self.run.mkdir(parents=True)
        receipt = self.run / "scores.json"
        receipt.write_bytes(b"{}")
        raw = self.run / "raw" / "metrics"
        raw.parent.mkdir()
        raw.write_bytes(b"measurement")
        other = self.run.parent / "other" / "metrics"
        other.parent.mkdir()
        other.write_bytes(b"previous run")
        (self.ws / "log.csv").write_bytes(b"sample")
        (self.ws / "empty").touch()
        names = [str(raw.relative_to(self.ws)), "log.csv"]
        saved = evidence_digests(self.ws, names, receipt)
        self.assertEqual(set(saved), {"working/pipelines/run1/raw/metrics", "log.csv"})
        raw.write_bytes(b"changed")
        self.assertNotEqual(evidence_digests(self.ws, names, receipt), saved)
        for invalid in (None, [], "log.csv", ["empty"], ["../log.csv"], ["missing"],
                        [str(receipt.relative_to(self.ws))], [str(other.relative_to(self.ws))]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                evidence_digests(self.ws, invalid, receipt)

    def test_does_not_read_hardlinks_or_write_outside_workspace(self):
        outside = self.ws.parent / "outside"
        outside.mkdir()
        private = outside / "private"
        private.write_bytes(b"external")
        (self.ws / "link.md").hardlink_to(private)
        (self.ws / "link.svg").hardlink_to(private)
        with self.assertRaises(ValueError):
            existing_manuscript(self.ws, "link.md", ".md")
        with self.assertRaises(ValueError):
            asset_digests(self.ws, self.main, ["link.svg"])
        with self.assertRaises(ValueError):
            preserve_original(self.main, self.ws, outside)
        self.assertEqual(list(outside.iterdir()), [private])

    def test_rejects_linked_directories_before_creating_subdirectories(self):
        outside = self.ws.parent / "outside"
        outside.mkdir()
        (outside / "main.md").write_bytes(b"outside")
        (outside / "fig.png").write_bytes(b"outside")
        link = self.ws / "working"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(outside), str(link))
        else:
            link.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "重解析点"):
            existing_manuscript(self.ws, "working/main.md", ".md")
        with self.assertRaisesRegex(ValueError, "重解析点"):
            asset_digests(self.ws, self.main, ["working/fig.png"])
        with self.assertRaisesRegex(ValueError, "重解析点"):
            preserve_original(self.main, self.ws, self.run)
        self.assertFalse((outside / "pipelines").exists())
        self.assertEqual(self.main.read_bytes(), self.original)
