"""Use throwaway local Git repositories only, without modifying any Git settings."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from agent_switch.research_git import ResearchGit
from agent_switch.research_pipeline import ResearchPipelineManager


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True).stdout


class ResearchGitTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[1] / ".test-tmp"
        scratch.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name) / "论文 仓库"
        self.ws.mkdir()
        self.artifacts = self.ws / "working" / "pipelines" / "test"
        self.artifacts.mkdir(parents=True)
        identity = patch.dict(os.environ, {
            **{k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")},
            "HOME": tmp.name, "XDG_CONFIG_HOME": tmp.name,
            "GIT_AUTHOR_NAME": "Test Author", "GIT_AUTHOR_EMAIL": "author@example.org",
            "GIT_COMMITTER_NAME": "Test Author", "GIT_COMMITTER_EMAIL": "author@example.org",
        }, clear=True)
        identity.start()
        self.addCleanup(identity.stop)
        git(self.ws, "init", "-q")

    def snapshot(self, code=None):
        return ResearchGit(self.ws, code or self.ws, self.artifacts)

    def test_commit_only_sources_and_preserve_staged_and_untracked_work(self):
        staged = self.ws / "pending.md"
        staged.write_text("keep", encoding="utf-8")
        git(self.ws, "add", "--", "pending.md")
        staged.write_text("keep too", encoding="utf-8")
        (self.ws / "notes.md").write_text("untracked", encoding="utf-8")
        before = git(self.ws, "status", "--porcelain", "-z")
        task = self.snapshot()
        (self.ws / "论文 1.tex").write_text("初稿", encoding="utf-8")
        (self.ws / "-code[1].py").write_text("v=1", encoding="utf-8")
        commits = task.commit("完成初稿", ["论文 1.tex", "-code[1].py"])
        self.assertEqual(commits, [git(self.ws, "rev-parse", "HEAD").decode().strip()])
        self.assertEqual(git(self.ws, "status", "--porcelain", "-z"), before)
        self.assertEqual(git(self.ws, "show", ":pending.md"), b"keep")
        self.assertEqual(staged.read_text(encoding="utf-8"), "keep too")
        self.assertEqual(set(git(self.ws, "ls-tree", "-z", "--name-only", "HEAD").decode().split("\0")),
                         {"论文 1.tex", "-code[1].py", ""})
        self.assertEqual(self.snapshot().commit("无新修改", []), [])
        task = self.snapshot()
        (self.ws / "论文 1.tex").write_text("修改稿", encoding="utf-8")
        task.commit("修改论文", ["论文 1.tex"])
        self.assertEqual(git(self.ws, "show", "HEAD:论文 1.tex").decode(), "修改稿")
        self.assertEqual(git(self.ws, "rev-list", "--count", "HEAD").strip(), b"2")
        self.assertEqual(git(self.ws, "status", "--porcelain", "-z"), before)

    def test_nested_repositories_and_supervision_outputs(self):
        nested = self.ws / "code"
        nested.mkdir()
        git(nested, "init", "-q")
        task = self.snapshot(nested)
        (self.artifacts / "notes.md").write_text("private", encoding="utf-8")
        logs = nested / "working" / "pipelines"
        logs.mkdir(parents=True)
        (logs / "progress.json").write_text("{}", encoding="utf-8")
        (nested / "method.py").write_text("x=1", encoding="utf-8")
        (self.ws / "intro.tex").write_text("text", encoding="utf-8")
        self.assertEqual(len(task.commit("实验和论文", ["method.py", str(self.ws / "intro.tex")])), 2)
        self.assertEqual(git(self.ws, "ls-tree", "--name-only", "HEAD").strip(), b"intro.tex")
        self.assertEqual(git(nested, "ls-tree", "--name-only", "HEAD").strip(), b"method.py")
        self.assertEqual(self.snapshot(nested).commit("无新修改", []), [])

    def test_subdirectory_of_same_repo_is_one_commit_and_ambiguous_paths_fail(self):
        nested = self.ws / "code"
        nested.mkdir()
        task = self.snapshot(nested)
        for repo in (nested, self.ws):
            (repo / "README.md").write_text("draft", encoding="utf-8")
        with self.assertRaises(ValueError):
            task.commit("文档", ["README.md"])
        self.assertEqual(len(task.commit("文档", [str(self.ws / "README.md"), "code/README.md"])), 1)

    def test_detect_unreported_changes_and_modifications_to_existing_edits(self):
        dirty = self.ws / "dirty.md"
        dirty.write_text("work1", encoding="utf-8")
        task = self.snapshot()
        (self.ws / "new.md").write_text("text", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "未报告"):
            task.commit("漏报", [])
        with self.assertRaises(ValueError):
            task.commit("已有修改", ["new.md", "dirty.md"])
        dirty.write_text("work2", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "任务开始前"):
            task.commit("误改", ["new.md"])
        self.assertEqual(git(self.ws, "ls-files"), b"")

    def test_private_files_large_data_and_path_escapes_cannot_be_committed(self):
        task = self.snapshot()
        for name in ("state.json", "data.csv", "model.bin", ".env", "working/pipelines/test/note.md"):
            (self.ws / name).write_bytes(b"private")
        self.assertEqual(task.commit("仅有数据和临时文件", []), [])
        for name in ("state.json", "model.bin", ".env", "working/pipelines/test/note.md",
                     "../a.py", str(self.ws.parent / "external.py"), "*.py"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                task.commit("危险路径", [name])
        for content in (b"\0", b"\xff", b"x" * (2 * 1024 * 1024 + 1), b"api_key = 'synthetic-value-123'",
                        b"https://test:sample@example.test/project",
                        b"ghp_" + b"X" * 30, b"-----BEGIN " + b"PRIVATE KEY-----"):
            (self.ws / "danger.py").write_bytes(content)
            with self.subTest(size=len(content)), self.assertRaises(ValueError):
                task.commit("敏感内容", ["danger.py"])
        self.assertEqual(git(self.ws, "ls-files"), b"")

    def test_preflight_both_repos_before_any_commit(self):
        nested = self.ws / "nested"
        nested.mkdir()
        git(nested, "init", "-q")
        task = self.snapshot(nested)
        (self.ws / "draft.md").write_text("text", encoding="utf-8")
        (nested / "bad.py").write_bytes(b"\0")
        with self.assertRaises(ValueError):
            task.commit("预检查", ["draft.md", "bad.py"])
        self.assertEqual(git(self.ws, "rev-list", "--all"), b"")
        self.assertEqual(git(self.ws, "ls-files"), b"")

    def test_hook_refusal_preserves_index_and_workspace(self):
        hook = self.ws / ".git" / "hooks" / "pre-commit"
        hook.write_bytes(b"#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        task = self.snapshot()
        path = self.ws / "paper.tex"
        path.write_bytes(b"draft")
        with self.assertRaisesRegex(RuntimeError, "Git commit"):
            task.commit("初稿", ["paper.tex"])
        self.assertEqual(git(self.ws, "ls-files"), b"")
        self.assertEqual(path.read_bytes(), b"draft")

    def test_workspace_must_not_fall_back_to_an_ancestor_repo(self):
        child = self.ws / "paper"
        child.mkdir()
        with self.assertRaisesRegex(ValueError, "根目录"):
            ResearchGit(child, child, child / "working")

    def test_partial_commit_keeps_first_hash_when_second_repo_refuses(self):
        nested = self.ws / "nested"
        nested.mkdir()
        git(nested, "init", "-q")
        hook = nested / ".git" / "hooks" / "pre-commit"
        hook.write_bytes(b"#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        task = self.snapshot(nested)
        (self.ws / "intro.tex").write_bytes(b"intro")
        (nested / "module.py").write_bytes(b"a=2")
        with self.assertRaisesRegex(RuntimeError, "部分仓库已提交") as raised:
            task.commit("修改", ["intro.tex", "module.py"])
        self.assertIn(git(self.ws, "rev-parse", "HEAD").decode().strip(), str(raised.exception))
        self.assertEqual(git(nested, "ls-files"), b"")
        self.assertEqual((nested / "module.py").read_bytes(), b"a=2")

    def test_concurrent_index_change_or_hardlink_rejected(self):
        task = self.snapshot()
        file = self.ws / "main.py"
        file.write_bytes(b"value=1")
        git(self.ws, "add", "--", "main.py")
        with self.assertRaisesRegex(ValueError, "暂存"):
            task.commit("手动暂存", ["main.py"])
        self.assertEqual(git(self.ws, "show", ":main.py"), b"value=1")
        task = self.snapshot()
        private = self.ws.parent / "external.txt"
        private.write_bytes(b"not part of the project")
        (self.ws / "link.txt").hardlink_to(private)
        with self.assertRaises(ValueError):
            task.commit("硬链接", ["link.txt"])
        self.assertEqual(git(self.ws, "ls-files").strip(), b"main.py")

    def _pipeline_manager(self):
        db = sqlite3.connect(":memory:", check_same_thread=False)
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        db_lock = threading.Lock()

        @contextmanager
        def connect():
            with db_lock, db:
                yield db

        manager = ResearchPipelineManager(SimpleNamespace(
            store=SimpleNamespace(root=self.ws.parent / "state", read=dict),
            _connect=connect, _broadcast=Mock(), get_settings=dict,
            list_pool=lambda: [{"node_id": "fake", "enabled": True, "protocol": "openai"}],
        ))
        self.addCleanup(manager.close)
        return manager

    def test_existing_paper_preflight_and_commit_preserve_user_index_and_backup(self):
        manager = self._pipeline_manager()
        manuscript = self.ws / "draft.md"
        manuscript.write_bytes(b"Original draft")
        params = {"template_id": "method_paper", "topic": "Polish", "execution_mode": "stage_by_stage",
                  "workspace_dir": str(self.ws), "start_mode": "existing",
                  "takeover_scopes": ["text"], "manuscript_filename": "draft.md"}
        with self.assertRaisesRegex(ValueError, "自动提交"):
            manager.start_pipeline(params)
        git(self.ws, "add", "--", "draft.md")
        git(self.ws, "commit", "-qm", "Original")
        (self.ws / "personal.md").write_bytes(b"keep staged")
        git(self.ws, "add", "--", "personal.md")

        def worker(pid, cancel, *, role, **kwargs):
            if role == "plan":
                result = {"decision": "assessed", "actions": ["text"], "figures": [], "summary": "assess"}
            else:
                self.assertEqual(role, "draft")
                manuscript.write_bytes(b"Revised draft")
                result = {"decision": "updated", "figures": [], "summary": "update", "files": [str(manuscript)]}
            return {"id": role, "result_text": f"<RESEARCH_RESULT>{json.dumps(result)}</RESEARCH_RESULT>"}

        manager._spawn_and_wait_one = worker
        pid = manager.start_pipeline(params, client_source="codex")["id"]
        assessed = manager.wait_pipeline(pid, timeout_seconds=30)
        self.assertEqual(assessed["status"], "awaiting_agent", assessed["error_message"])
        manager.resume_pipeline(pid, handoff_id=assessed["artifacts"]["research"]["handoff_id"])
        edited = manager.wait_pipeline(pid, timeout_seconds=30)
        self.assertEqual(edited["status"], "awaiting_agent", edited["error_message"])
        self.assertEqual(edited["current_stage_idx"], 4)
        self.assertEqual(Path(edited["artifacts"]["original_manuscript_path"]).read_bytes(), b"Original draft")
        self.assertEqual(git(self.ws, "show", "HEAD:draft.md"), b"Revised draft")
        self.assertEqual(git(self.ws, "ls-tree", "--name-only", "HEAD").strip(), b"draft.md")
        self.assertEqual(git(self.ws, "show", ":personal.md"), b"keep staged")

    def test_method_pipeline_commits_experiment_and_hands_back_to_agent(self):
        code = self.ws / "code"
        code.mkdir()
        git(code, "init", "-q")
        (code / "user.md").write_bytes(b"keep staged")
        git(code, "add", "--", "user.md")
        manager = self._pipeline_manager()
        protocol = {
            "method": "ours", "baselines": ["base"], "metric": "loss", "aggregation": "mean",
            "benchmark": "fixture", "direction": "min",
        }

        def worker(pid, cancel, *, role, workspace_dir, **kwargs):
            if role == "plan":
                result = {"decision": "feasible", "protocol": protocol, "summary": "plan"}
            else:
                self.assertEqual(role, "experiment")
                self.assertEqual(Path(workspace_dir), code)
                source = code / "experiment.py"
                source.write_bytes(b"result = 1")
                run_id = manager.get_pipeline(pid)["artifacts"]["research"]["run_id"]
                folder = code / "working" / "pipelines" / run_id
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "scores.json").write_text(json.dumps({
                    "run_id": run_id, "protocol": protocol, "split": "validation",
                    "complete": True, "scores": {"ours": 1, "base": 2},
                }), encoding="utf-8")
                (folder / "event.json").write_text(json.dumps({
                    "run_id": run_id, "event_id": "fixture", "state": "complete",
                }), encoding="utf-8")
                result = {"decision": "monitor", "summary": "experiment", "files": [str(source)]}
            return {"id": role, "result_text": f"<RESEARCH_RESULT>{json.dumps(result)}</RESEARCH_RESULT>"}

        manager._spawn_and_wait_one = Mock(side_effect=worker)
        pid = manager.start_pipeline({
            "template_id": "method_paper", "workflow": "method_paper", "git_commit": True, "topic": "synthetic test", "execution_mode": "stage_by_stage",
            "workspace_dir": str(self.ws), "code_workspace_dir": str(code),
        }, client_source="codex")["id"]
        self.assertTrue(manager._done_events[pid].wait(30))
        plan = manager.get_pipeline(pid)
        self.assertEqual(plan["status"], "awaiting_agent", plan["error_message"])
        handoff = plan["artifacts"]["research"]["handoff_id"]
        manager.resume_pipeline(pid, handoff_id=handoff)
        self.assertTrue(manager._done_events[pid].wait(30))
        finished = manager.get_pipeline(pid)
        self.assertEqual(finished["status"], "awaiting_agent", finished["error_message"])
        self.assertEqual(finished["current_stage_idx"], 2)
        state = finished["artifacts"]["research"]
        self.assertNotEqual(state["handoff_id"], handoff)
        self.assertEqual(state["event_id"], "fixture")
        self.assertEqual(state["history"][0]["commits"], [])
        self.assertEqual(state["history"][1]["commits"], [git(code, "rev-parse", "HEAD").decode().strip()])
        self.assertEqual(git(code, "ls-tree", "--name-only", "HEAD").strip(), b"experiment.py")
        self.assertEqual(git(code, "show", ":user.md"), b"keep staged")
        self.assertEqual(git(self.ws, "rev-list", "--all"), b"")
        self.assertEqual(manager._spawn_and_wait_one.call_count, 2)

    def test_retry_uses_original_dirty_set_and_rejects_foreign_or_incomplete_baselines(self):
        personal = self.ws / "personal.md"
        personal.write_bytes(b"private note")
        task = self.snapshot()
        saved = json.dumps(task.baseline(), ensure_ascii=False)
        self.assertNotIn("private note", saved)
        self.assertNotIn("personal.md", saved)
        self.assertNotIn(self.ws.name, saved)
        (self.ws / "worker.py").write_bytes(b"value=1")
        with self.assertRaisesRegex(ValueError, "未报告"):
            task.commit("漏报", [])
        baseline = json.loads(saved)
        with self.assertRaisesRegex(ValueError, "基准"):
            ResearchGit(self.ws, self.ws, self.artifacts.parent / "another", baseline=baseline)
        with self.assertRaisesRegex(ValueError, "基准"):
            ResearchGit(self.ws, self.ws, self.artifacts, baseline={**baseline, "changes": {}})
        retry = ResearchGit(self.ws, self.ws, self.artifacts, baseline=baseline)
        with self.assertRaises(ValueError):
            retry.commit("不能包含用户改动", ["worker.py", "personal.md"])
        self.assertEqual(len(retry.commit("重试后提交", ["worker.py"])), 1)
        self.assertEqual(git(self.ws, "ls-tree", "--name-only", "HEAD").strip(), b"worker.py")
        with self.assertRaisesRegex(ValueError, "基准"):
            ResearchGit(self.ws, self.ws, self.artifacts, baseline=baseline)
