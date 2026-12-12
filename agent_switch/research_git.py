"""Commit only the source changes declared by a single research task."""
from __future__ import annotations

from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile


_SOURCE = frozenset("""
    .py .pyi .pyx .r .rmd .jl .m .c .cpp .cc .cu .cuh .h .hpp .java .rs .go
    .js .jsx .ts .tsx .cjs .mjs .css .html .sh .bash .ps1 .bat .cmd .sql
    .tex .bib .bst .cls .sty .ltx .typ .md .mdx .qmd .rst .txt .yaml .yml
    .toml .cfg .ini .json .xml .cmake .lua .scala .rb .dart .swift .kt
""".split())
_PRIVATE = frozenset("""
    .git .githooks .github .ssh .venv .codex .claude .runtime __pycache__
    venv node_modules build dist secrets credentials backups profiles
    auth.json credentials.json state.json accounts.json
""".split())
_DATA = frozenset("logs data datasets outputs results checkpoints runs wandb".split())
_SECRET = re.compile(
    r"-----BEGIN (?:[A-Z ]+)?PRIVATE KEY-----|"
    r"\b(?:sk-[\w-]{16,}|gh[pousr]_\w{20,}|github_pat_\w{20,}|AIza[\w-]{30,}|"
    r"(?:AKIA|ASIA)[A-Z0-9]{16}|eyJ[\w-]{6,}\.[\w-]{6,}\.[\w-]{6,})\b|"
    r"(?i:\b[a-z][a-z0-9+.-]{0,31}://[^\s/@:]+:[^\s/@]+@)|"
    r"""(?i:\b(?:api[_-]?key|(?:access|refresh)[_-]?token|client[_-]?secret|password|"""
    r"""authorization|cookie|credential|token|secret)["']?\s*[:=]\s*["']?(?:Bearer\s+)?"""
    r"""[\w+/=.~-]{8,}(?![\w+/=.~(-]))"""
)
_MAX_BYTES = 2 * 1024 * 1024


def _git(root: Path, *args: str, index: Path | None = None, data: bytes = b"") -> bytes:
    # A caller's GIT_DIR / GIT_INDEX_FILE must never redirect a research commit.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")
           or k.upper().startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))}
    env["GIT_TERMINAL_PROMPT"] = "0"
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    executable = shutil.which("git")
    if not executable:
        raise ValueError("无法找到 Git，请检查安装路径。")
    try:
        result = subprocess.run(
            [executable, "--no-optional-locks", "--literal-pathspecs", "-c", "core.fsmonitor=false", *args],
            cwd=root, input=data, capture_output=True, timeout=60, env=env,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"Git {args[0]} 无法运行或超时，请检查仓库状态。") from exc
    if result.returncode:
        # Hook output can contain private source or credentials.
        raise RuntimeError(f"Git {args[0]} 失败，请检查仓库、提交身份和 Git 钩子。")
    return result.stdout


def _source(rel: Path) -> bool:
    parts = {part.casefold() for part in rel.parts}
    name = rel.name.casefold()
    if parts & _PRIVATE or name.startswith((".env", "config.local.", "credentials.", "secrets.")):
        return False
    if parts & _DATA and rel.suffix.casefold() in {".json", ".txt", ".xml"}:
        return False
    return name in {"readme", "makefile", "dockerfile"} or rel.suffix.casefold() in _SOURCE


def _check_text(data: bytes):
    if len(data) > _MAX_BYTES or b"\0" in data:
        raise ValueError("仅能自动提交不超过 2 MiB 的 UTF-8 源码或文本文件。")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeError:
        raise ValueError("无法自动提交非 UTF-8 文本。") from None
    if _SECRET.search(text):
        raise ValueError("发现疑似凭据或密钥，已阻止自动提交。")


def _revision(root: Path) -> tuple[bytes, bytes]:
    # Include the branch name, also for a repository with no initial commit.
    branch = _git(root, "symbolic-ref", "HEAD").strip()
    return branch, _git(root, "rev-parse", "--revs-only", "HEAD").strip()


def _path_key(path: Path) -> str:
    return hashlib.sha256(os.fsencode(os.path.normcase(path))).hexdigest()


def _fingerprints(changes: dict) -> dict[str, str]:
    return {_path_key(path): hashlib.sha256(status + (digest or b"")).hexdigest()
            for path, (_, status, digest) in changes.items()}


def _read_source(root: Path, path: Path) -> bytes:
    current = root
    for part in path.relative_to(root).parts:
        current = current / part
        info = current.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("自动提交禁止符号链接和目录联接。")
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _MAX_BYTES:
        raise ValueError("仅能自动提交不超过 2 MiB 的普通源码或文本文件。")
    with path.open("rb") as stream:
        return stream.read(_MAX_BYTES + 1)


def _prepare(root: Path, names: list[str], head: bytes, stack: ExitStack) -> tuple[Path, bytes]:
    # Leave the user's real index untouched, including on failed hooks.
    git_dir = Path(_git(root, "rev-parse", "--absolute-git-dir").decode().strip())
    if any((git_dir / state).exists() for state in (
        "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply", "rebase-merge",
    )):
        raise ValueError("Git 正在合并、变基或处理其他操作，无法自动提交。")
    index = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=git_dir))) / "index"
    _git(root, "read-tree", head.decode() if head else "--empty", index=index)
    paths = b"".join(name.encode() + b"\0" for name in names)
    _git(root, "add", "--pathspec-from-file=-", "--pathspec-file-nul", index=index, data=paths)
    staged = _git(root, "diff", "--cached", "--name-only", "--no-renames", "-z", index=index)
    if set(staged.split(b"\0")) != set(paths.split(b"\0")):
        raise ValueError("暂存文件清单与任务结果不一致。")
    for name in names:
        _check_text(name.encode())
        _check_text(_git(root, "show", ":" + name, index=index))
    return index, paths


def _commit(root: Path, title: str, index: Path, paths: bytes, staged: bytes) -> str:
    tree = _git(root, "write-tree", index=index).strip()
    _git(root, "commit", "-m", title.strip(), index=index)
    sha = _git(root, "rev-parse", "HEAD").decode().strip()
    if (_git(root, "rev-parse", sha + "^{tree}").strip() != tree
            or _git(root, "ls-files", "--stage", "-z") != staged):
        raise RuntimeError(f"已生成 Git 提交 {sha}，期间文件或暂存区被修改，请核对仓库状态。")
    # Synchronize only task paths. Never rewrite working-tree files.
    try:
        _git(root, "restore", "--staged", "--source=" + sha, "--pathspec-from-file=-",
             "--pathspec-file-nul", data=paths)
    except RuntimeError as exc:
        raise RuntimeError(f"已生成 Git 提交 {sha}，同步暂存区失败，请核对仓库状态。") from exc
    return sha


class ResearchGit:
    """Snapshot a task before dispatch, then verify both repositories before committing."""

    def __init__(self, workspace: Path, code_workspace: Path, pipeline_dir: Path, baseline: dict | None = None):
        self.workspace = Path(workspace).resolve(strict=True)
        self.code = Path(code_workspace or workspace).resolve(strict=True)
        self.pipeline_dir = Path(pipeline_dir).resolve()
        self.excluded = (self.pipeline_dir, self.workspace / "working" / "pipelines",
                         self.code / "working" / "pipelines")
        self.roots = {}
        for folder in dict.fromkeys((self.workspace, self.code)):
            try:
                root = Path(_git(folder, "rev-parse", "--show-toplevel").decode().strip()).resolve()
            except RuntimeError as exc:
                raise ValueError(f"已启用自动提交，工作区必须是 Git 仓库：{folder}") from exc
            if root != folder and root != self.workspace:
                raise ValueError(f"请指定 Git 仓库根目录，避免提交至上级仓库：{folder}")
            if root not in self.roots:
                self.roots[root] = _revision(root)
        if baseline is None:
            self.before = _fingerprints(self._changes())
        else:
            before = baseline.get("changes") if isinstance(baseline, dict) else None
            if not isinstance(before, dict) or not all(
                isinstance(v, str) and re.fullmatch("[0-9a-f]{64}", v)
                for pair in before.items() for v in pair
            ):
                raise ValueError("无法验证任务开始时的 Git 工作区状态。")
            self.before = dict(before)
            if baseline != self.baseline():
                raise ValueError("Git 工作区、分支、提交或任务基准已改变，请先核对仓库状态。")

    def baseline(self) -> dict:
        """Persist only digests, so retrying a failed worker preserves its original scope."""
        identity = hashlib.sha256()
        for path in (self.workspace, self.code, self.pipeline_dir):
            identity.update(_path_key(path).encode())
        for root, (branch, head) in self.roots.items():
            identity.update(_path_key(root).encode() + branch + b"\0" + head)
        identity.update(json.dumps(self.before, sort_keys=True).encode())
        return {"identity": identity.hexdigest(), "changes": dict(self.before)}

    def check_existing_source(self, path: Path) -> None:
        """Do not edit a user's uncommitted manuscript only to reject it at commit time."""
        root = max((r for r in self.roots if path.is_relative_to(r)), key=lambda r: len(r.parts))
        rel = path.relative_to(root)
        if (_path_key(path) in self.before or not _source(rel)
                or not _git(root, "ls-files", "-z", "--", rel.as_posix())):
            raise ValueError("自动提交需要主稿已纳入 Git 且没有未提交改动。请先保存原稿版本，或关闭本次自动提交。")

    def _changes(self) -> dict:
        changes = {}
        for root in self.roots:
            status = _git(root, "status", "--porcelain=v1", "-z", "--no-renames",
                          "--untracked-files=all", "--ignore-submodules=all")
            for entry in status.split(b"\0"):
                if not entry or entry.endswith(b"/"):
                    continue
                rel = Path(entry[3:].decode())
                path = root / rel
                if not _source(rel) or any(path.is_relative_to(d) for d in self.excluded):
                    continue
                try:
                    digest = hashlib.sha256(_read_source(root, path)).digest()
                except (OSError, ValueError):
                    digest = None
                changes[path] = (root, entry[:2], digest)
        return changes

    def commit(self, title: str, files: list[str]) -> list[str]:
        if not isinstance(files, list) or not all(isinstance(s, str) and s.strip() for s in files):
            raise ValueError("自动提交需要明确列出本次修改的代码和文本文件。")
        if not isinstance(title, str) or not title.strip() or "\0" in title:
            raise ValueError("缺少有效的 Git 提交说明。")
        _check_text(title.encode())
        now = self._changes()
        fingerprints = _fingerprints(now)
        if any(fingerprints.get(key) != value for key, value in self.before.items()):
            raise ValueError("任务开始前已有的修改发生变化，请先核对 Git 工作区。")
        pending = {path for path in now if _path_key(path) not in self.before}
        declared = set()
        for raw in files:
            name = Path(raw)
            if ".." in name.parts or "\0" in raw or (name.anchor and not name.is_absolute()):
                raise ValueError("自动提交文件路径无效。")
            # Match Git's own filenames, never forward a worker-provided pathspec.
            matches = {self.workspace / name, self.code / name} & pending
            if len(matches) != 1:
                raise ValueError("仅能提交本次修改的源码和文本，请检查路径、重名、忽略规则或已有修改。")
            declared.update(matches)
        if pending - declared:
            raise ValueError("存在未报告的代码或文本变更，已阻止自动提交。")

        groups = {}
        for path in sorted(declared):
            root, status, digest = now[path]
            if status not in (b" M", b"??"):
                raise ValueError("自动提交仅接受未暂存的新增或修改，不处理删除、冲突或暂存变更。")
            data = _read_source(root, path)
            _check_text(data)
            if hashlib.sha256(data).digest() != digest:
                raise ValueError("自动提交文件发生并发变化。")
            groups.setdefault(root, []).append(path.relative_to(root).as_posix())

        commits = []
        with ExitStack() as stack:
            prepared = {}
            for root, revision in self.roots.items():
                if _revision(root) != revision:
                    raise ValueError("任务期间 Git 分支或提交已改变，请先核对仓库状态。")
                if root in groups:
                    prepared[root] = _prepare(root, groups[root], revision[1], stack)

            try:
                for root, (index, paths) in prepared.items():
                    staged = _git(root, "ls-files", "--stage", "-z")
                    if _revision(root) != self.roots[root] or self._changes() != now:
                        raise ValueError("提交前仓库发生并发变化。")
                    commits.append(_commit(root, title, index, paths, staged))
                    for name in groups[root]:
                        now.pop(root / name)
            except (RuntimeError, ValueError) as exc:
                if commits:
                    raise RuntimeError(f"部分仓库已提交（{', '.join(commits)}）。{exc}") from exc
                raise
        return commits
