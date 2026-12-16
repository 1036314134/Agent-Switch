"""Research Skill configuration and local module selection."""
import os
from pathlib import Path
import tempfile
import unittest

from agent_switch.skill_bindings import available_modules, normalize_skill_bindings, resolve_bindings


class BindingValidationTests(unittest.TestCase):
    def test_inheritance_disable_defaults_and_limits(self):
        self.assertIsNone(normalize_skill_bindings(None))
        self.assertEqual(normalize_skill_bindings([]), [])
        self.assertEqual(normalize_skill_bindings([
            {"name": "Writer"}, {"name": "check", "required": True,
                                 "modules": [r"rules\MODULE.md", "rules/MODULE.md", "参考.md"]},
        ]), [
            {"name": "Writer", "required": False, "modules": []},
            {"name": "check", "required": True, "modules": ["rules/MODULE.md", "参考.md"]},
        ])
        modules = [f"rules/{i}.md" for i in range(16)]
        bindings = [{"name": f"tool-{i}", "modules": modules} for i in range(8)]
        self.assertEqual([b["modules"] for b in normalize_skill_bindings(bindings)], [modules] * 8)
        for invalid in (bindings + [{"name": "extra"}], [{"name": "tool", "modules": modules + ["extra.md"]}],
                        {}, ["tool"], [{}], [{"name": "tool", "path": "other"}], [{"name": "../tool"}],
                        [{"name": "tool", "required": 1}], [{"name": "tool", "modules": "note.md"}],
                        [{"name": "Research-Iteration"}], [{"name": "tool"}, {"name": "TOOL"}]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                normalize_skill_bindings(invalid)

    def test_modules_must_be_relative_markdown_paths(self):
        for path in (None, "", "SKILL.md", "skill.MD", "file.txt", "/absolute.md", r"C:\outside.md",
                     r"\\host\share\file.md", "../outside.md", r"rules\..\outside.md", "./rules.md",
                     "rules//file.md", ".private/file.md", "rules./file.md", "rules /file.md",
                     "file.md:stream.md", "a\x00.md", "a\n.md", "a" * 510 + ".md"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                normalize_skill_bindings([{"name": "tool", "modules": [path]}])
        if os.name == "nt":
            with self.assertRaises(ValueError):
                normalize_skill_bindings([{"name": "tool", "modules": ["guide.md", "GUIDE.md"]}])


class LocalBindingTests(unittest.TestCase):
    def setUp(self):
        base = Path(__file__).resolve().parents[1] / ".test-tmp"
        base.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.skill = self.root / "Writer"

    def write_module(self, name, content=b"# Instructions"):
        file = self.skill / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)

    def test_module_picker_and_resolution_exclude_redirects(self):
        for name in ("SKILL.md", "z/MODULE.md", "a.md", "guide/b.md", "notes.txt",
                     ".hidden/rules.md", "node_modules/docs.md", "__pycache__/docs.md"):
            self.write_module(name)
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "rules.md").write_text("Outside", encoding="utf-8")
        link = self.skill / "redirect"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(outside), str(link))
        else:
            link.symlink_to(outside, target_is_directory=True)
        self.assertEqual(available_modules(self.skill), ["z/MODULE.md", "a.md", "guide/b.md"])
        binding = {"name": "writer", "modules": ["redirect/rules.md", "a.md"]}
        self.assertEqual(resolve_bindings([binding], [self.skill]),
                         [{"name": "Writer", "required": False, "modules": ["a.md"]}])
        with self.assertRaisesRegex(ValueError, "redirect/rules.md"):
            resolve_bindings([{**binding, "required": True}], [self.skill])

    def test_missing_skill_or_entry_is_skipped_only_when_optional(self):
        binding = {"name": "Writer", "modules": ["valid.md"]}
        self.write_module("valid.md")
        for dirs in ([], [self.skill]):
            with self.subTest(dirs=dirs):
                self.assertEqual(resolve_bindings([binding], dirs), [])
                with self.assertRaisesRegex(ValueError, "Writer"):
                    resolve_bindings([{**binding, "required": True}], dirs)

    def test_required_binding_uses_installed_name_and_requested_module_order(self):
        for name in ("SKILL.md", "notes.md", "review/MODULE.md"):
            self.write_module(name)
        binding = {"name": "writer", "required": True, "modules": ["notes.md", r"review\MODULE.md"]}
        self.assertEqual(resolve_bindings([binding], [self.skill]), [
            {"name": "Writer", "required": True, "modules": ["notes.md", "review/MODULE.md"]}])

    def test_optional_bad_modules_are_omitted_and_required_ones_rejected(self):
        self.write_module("SKILL.md")
        self.write_module("good.md", b"\xef\xbb\xbfGood")
        binding = {"name": "Writer", "modules": ["good.md", "bad.md"]}
        for kind, content in (("missing", None), ("blank", b" \n"), ("binary", b"x\x00"),
                              ("encoding", b"\xff"), ("oversized", b"x" * (2 * 1024 * 1024 + 1))):
            with self.subTest(kind=kind):
                if content is not None:
                    self.write_module("bad.md", content)
                self.assertEqual(resolve_bindings([binding], [self.skill]),
                                 [{"name": "Writer", "required": False, "modules": ["good.md"]}])
                with self.assertRaisesRegex(ValueError, "bad.md"):
                    resolve_bindings([{**binding, "required": True}], [self.skill])
