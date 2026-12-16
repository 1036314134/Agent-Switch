"""Per-task local skill selection and verification for research workers."""
from __future__ import annotations

from functools import lru_cache
import os
from pathlib import Path
import re
import secrets
import stat
import time

from .codex_cli_runner import BLOCKED_SUBAGENT_SKILLS, _SKILL_NAME_RE
from .storage import atomic_write


def _linked(path):
    if os.name == "nt":
        return bool(path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    return path.is_symlink()


def _ignore_files(folder, names):
    return {name for name in names if name.startswith(".") or name in ("node_modules", "__pycache__")
            or _linked(Path(folder) / name)}


def _module_name(name):
    if not isinstance(name, str) or len(name) > 512:
        raise ValueError("请选择 Skill 目录内的 Markdown 子模块。")
    name = name.replace("\\", "/")
    if (not name.lower().endswith(".md") or name.lower() == "skill.md"
            or re.search(r'[\x00-\x1f:*?"<>|]', name)
            or any(not part or part.startswith(".") or part.endswith((" ", ".")) for part in name.split("/"))):
        raise ValueError("子模块必须是 Skill 目录内的相对 Markdown 路径，入口 SKILL.md 已自动包含。")
    return name


@lru_cache(maxsize=128)
def _catalog(root, epoch):
    # Scanning the larger installed research suites on every SSE snapshot is expensive.
    result = []
    for directory, folders, files in os.walk(root):
        try:
            folders[:] = sorted(set(folders) - _ignore_files(directory, folders))
        except OSError:
            folders.clear()
        for name in files:
            if not name.lower().endswith(".md"):
                continue
            path = Path(directory) / name
            try:
                if not _linked(path):
                    result.append(_module_name(path.relative_to(root).as_posix()))
            except (ValueError, OSError):
                continue
    return tuple(sorted(result, key=lambda p: (not p.lower().endswith("/module.md"), p.casefold())))


def available_modules(path):
    return list(_catalog(Path(path), int(time.monotonic() // 30)))


def _read_file(root, relative):
    # Validate again when the worker starts, including after a queue or failover.
    try:
        file = root / relative
        if (_linked(file) or not file.is_file() or file.resolve(strict=True) != root.resolve() / relative
                or file.stat().st_size > 2 * 1024 * 1024):
            raise ValueError()
        data = file.read_bytes()
        if not data.decode("utf-8-sig").strip() or b"\x00" in data:
            raise ValueError()
        return data
    except (OSError, ValueError, RuntimeError):
        raise ValueError(f"Skill 文件缺失、不可读或路径不安全：{root.name}/{relative}") from None


def normalize_skill_bindings(value):
    """None inherits. An empty list explicitly disables automatic selection."""
    if value is None:
        return None
    if not isinstance(value, list) or len(value) > 8:
        raise ValueError("每个任务最多可配置 8 个 Skill。")
    result, seen = [], set()
    for item in value:
        if not isinstance(item, dict) or set(item) - {"name", "required", "modules"}:
            raise ValueError("Skill 配置无效。")
        name = item.get("name")
        if not isinstance(name, str) or not _SKILL_NAME_RE.fullmatch(name):
            raise ValueError("请使用有效的 Skill 目录名。")
        if name.lower() in BLOCKED_SUBAGENT_SKILLS or name.lower() in seen:
            raise ValueError(f"Skill「{name}」重复或禁止挂载到子代理。")
        seen.add(name.lower())
        required = item.get("required", False)
        modules = item.get("modules", [])
        if not isinstance(required, bool) or not isinstance(modules, list) or len(modules) > 16:
            raise ValueError("请检查 Skill 必需设置，每个 Skill 最多选择 16 个子模块。")
        modules = list(dict.fromkeys(_module_name(m) for m in modules))
        if len(set(map(os.path.normcase, modules))) != len(modules):
            raise ValueError("不能重复选择同一个子模块。")
        result.append({"name": name, "required": required, "modules": modules})
    return result


def resolve_bindings(bindings, directories):
    """Use actual installed names and files, never absolute paths from a task."""
    installed = {p.name.lower(): p for p in directories}
    result = []
    for item in normalize_skill_bindings(bindings) or []:
        root = installed.get(item["name"].lower())
        if root is None:
            if item["required"]:
                raise ValueError(f"未找到必需的 Skill「{item['name']}」。")
            continue
        modules = []
        for relative in ["SKILL.md", *item["modules"]]:
            try:
                _read_file(root, relative)
            except ValueError:
                if item["required"]:
                    raise
                if relative == "SKILL.md":
                    break
                continue
            if relative != "SKILL.md":
                modules.append(relative)
        else:
            result.append({**item, "name": root.name, "modules": modules})
    return result


class SkillReadCheck:
    """A fresh set of receipts per attempt. Only checked copies contain their values."""

    def __init__(self, bindings):
        self.required = {b["name"]: ["SKILL.md", *b["modules"]] for b in bindings if b["required"]}
        self.optional = {b["name"]: b["modules"] for b in bindings if not b["required"]}
        self.receipts = {}
        self.observed = set()

    def copy_skill(self, src, dst):
        # Never add markers to an installed file, hard link or mounted directory.
        dst.mkdir(parents=True)
        for relative in self.required[src.name]:
            data = _read_file(src, relative)
            marker = "AS-READ-" + secrets.token_hex(8)
            target = dst / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(target, data + f"\n\n{marker}\n".encode())
            self.receipts[f"{src.name}/{relative}"] = marker

    def observe_read(self, output):
        """Only called for successful tool output, before any truncation for the UI."""
        if not isinstance(output, str):
            return False
        found = {name for name, marker in self.receipts.items() if marker in output}
        self.observed.update(found)
        return bool(found)

    def prompt(self, text, root, staged):
        optional = [f"{name}/{m}" for name in staged for m in self.optional.get(name, [])]
        if optional:
            text += "\n可按需阅读以下 Skill 子模块：\n" + "\n".join(optional)
        if not self.required:
            return text
        expected = [f"{name}/{sub}" for name, files in self.required.items() for sub in files]
        if self.receipts.keys() != set(expected):
            raise ValueError("必需 Skill 的阅读副本不完整，已停止启动。")
        return (text + "\n\n【必读 Skill】开始任务前，逐一完整阅读以下本次专用副本，按授权范围执行。"
                "仅以下路径含有本次回执，不要用项目副本或原生目录的同名文件代替。"
                "每次调用只读一份文件，长文件分段读到末尾，输出截断时补读遗漏部分。"
                "每份文件末尾各有一个 AS-READ- 开头的阅读回执，不要只提取标记。"
                "请在最终回答的末尾另起一行，原样列出全部回执，空格分隔。回执由程序移除，禁止写入交付文件。"
                "若无法读取，停止操作并说明原因。\n" + "\n".join(str(root / name) for name in expected))

    def no_receipts(self, text):
        return bool(self.receipts) and not self.observed and not any(m in text for m in self.receipts.values())

    def verify(self, text):
        missing = [name for name, marker in self.receipts.items() if name not in self.observed and marker not in text]
        if not self.receipts or missing:
            raise ValueError("未收到完整的 Skill 阅读回执，已停止推进。请核对 " + "、".join(missing or self.required))
        for marker in self.receipts.values():
            text = text.replace(marker, "")
        if not text.strip():
            raise ValueError("子代理只返回了 Skill 阅读回执，缺少任务结果。")
        return text.strip()
