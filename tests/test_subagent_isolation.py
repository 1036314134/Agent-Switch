import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent_switch.subagent_isolation import (
    capture_git_snapshot, compute_scope_audit, save_quarantine_contract, write_quarantine_file,
)


class QuarantineTests(unittest.TestCase):
    def test_quarantine_directory_and_its_parent_must_not_be_links(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            outside = root / "outside"
            outside.mkdir()
            redirected = root / "redirected"
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(outside), str(redirected))
            else:
                redirected.symlink_to(outside, target_is_directory=True)

            for directory in (redirected, redirected / "run"):
                with self.subTest(directory=directory):
                    with self.assertRaisesRegex(ValueError, "符号链接或重解析点"):
                        write_quarantine_file(directory, "derivation.md", "fixture")
                    with self.assertRaisesRegex(ValueError, "符号链接或重解析点"):
                        save_quarantine_contract(directory, {"summary": "fixture"})
            self.assertEqual(list(outside.iterdir()), [])

    def test_quarantine_file_and_contract_must_not_be_symlinks(self):
        with tempfile.TemporaryDirectory() as temp:
            quarantine = Path(temp).resolve()
            contract = quarantine / "contract.json"
            contract.write_text('{"summary":"original"}', encoding="utf-8")
            derivation = quarantine / "derivation.md"
            lstat = Path.lstat

            def symlink_stat(path):
                if path in (contract, derivation):
                    return SimpleNamespace(st_mode=stat.S_IFLNK)
                return lstat(path)

            # Exercise file symlink metadata on Windows accounts without symlink privileges.
            with patch.object(Path, "lstat", symlink_stat):
                with self.assertRaisesRegex(ValueError, "符号链接或重解析点"):
                    save_quarantine_contract(quarantine, {"summary": "fixture"})
                with self.assertRaisesRegex(ValueError, "符号链接或重解析点"):
                    write_quarantine_file(quarantine, "derivation.md", "fixture")
            self.assertEqual(contract.read_text(encoding="utf-8"), '{"summary":"original"}')
            self.assertFalse(derivation.exists())


class ScopeAuditTests(unittest.TestCase):
    def test_nested_workspace_reports_only_its_changes(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            workspace = repo / "project"
            workspace.mkdir()
            tracked = workspace / "tracked.txt"
            tracked.write_text("initial", encoding="utf-8")
            sibling = repo / "outside.txt"
            sibling.write_text("initial", encoding="utf-8")
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "add", "--", "."], check=True)
            before = capture_git_snapshot(workspace)
            self.assertEqual(set(before["files"]), {"tracked.txt"})

            tracked.unlink()
            sibling.write_text("modified outside the task", encoding="utf-8")
            (workspace / "文件.txt").write_text("new", encoding="utf-8")
            audit = compute_scope_audit(workspace, before, ["tracked.txt"], ["tracked.txt"])
            self.assertEqual(audit["actual_changed_files"], ["tracked.txt", "文件.txt"])
            self.assertEqual(audit["out_of_scope_files"], ["文件.txt"])
            self.assertEqual(audit["unclaimed_changes"], ["文件.txt"])
            self.assertEqual(compute_scope_audit(workspace, None)["actual_changed_files"], [])
