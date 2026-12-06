import subprocess
import tempfile
import unittest
from pathlib import Path

from agent_switch.subagent_isolation import capture_git_snapshot, compute_scope_audit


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
