"""Validate a paper takeover and fingerprint its source and referenced figures."""
from __future__ import annotations

import hashlib
import ntpath
from pathlib import Path, PureWindowsPath
import re
import stat


FIGURE_SUFFIXES = (".eps", ".pdf", ".png", ".svg", ".jpg", ".jpeg", ".webp", ".tif", ".tiff")


def _relative_name(name: str) -> Path:
    if not isinstance(name, str) or not name.strip() or name.endswith(("/", "\\")):
        raise ValueError("请填写论文工作区内的相对文件路径。")
    rel = PureWindowsPath(name)
    if (rel.anchor or not rel.parts or re.search(r'[<>:"|?*\x00-\x1f]', name)
            or any(part.endswith((".", " ")) or part.casefold() == ".git" for part in rel.parts)):
        raise ValueError("文件路径必须位于论文工作区内，不能使用上级目录或非法文件名。")
    reserved = ntpath.isreserved(name) if hasattr(ntpath, "isreserved") else rel.is_reserved()
    if reserved:
        raise ValueError("不能使用系统保留的文件名。")
    return Path(*rel.parts)


def _in_runs(relative: Path) -> bool:
    return relative.as_posix().casefold().startswith("working/pipelines/")


def _check_path(workspace: Path, path: Path, *, create_dirs: bool = False) -> None:
    """Inspect each component before following it, including Windows junctions."""
    if not path.is_relative_to(workspace) or ".." in path.parts:
        raise ValueError("文件路径必须位于论文工作区内。")
    current = workspace
    try:
        for part in ("", *path.relative_to(workspace).parts):
            current /= part
            if create_dirs and part:
                current.mkdir(exist_ok=True)
            info = current.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError("主稿、图文件及备份路径不能使用符号链接或重解析点。")
            if create_dirs or current != path:
                if not stat.S_ISDIR(info.st_mode):
                    raise ValueError(f"无效的论文目录：{current}")
            elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_size:
                raise ValueError(f"请选择非空的普通文件，不能使用硬链接：{path}")
        # Prevent Windows short-path aliases from bypassing protected names.
        if path.resolve(strict=True) != path.absolute():
            raise ValueError("请使用论文文件的实际路径。")
    except OSError as exc:
        raise ValueError(f"无法访问论文文件或目录：{current}") from exc


def _manuscript_bytes(workspace: Path, manuscript: Path) -> bytes:
    _check_path(workspace, manuscript)
    try:
        data = manuscript.read_bytes()
        text = data.decode("utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise ValueError("主稿必须是可读取的 UTF-8 文本。") from exc
    if not text.strip() or re.search(r"[\x00-\x08\x0b\x0e-\x1f\x7f]", text):
        raise ValueError("主稿内容为空或包含二进制数据。")
    return data


def existing_manuscript(workspace: Path, filename: str, suffix: str) -> Path:
    relative = _relative_name(filename)
    if _in_runs(relative):
        raise ValueError("不能选择流水线运行目录中的主稿。")
    if suffix not in (".tex", ".md") or relative.suffix.lower() != suffix:
        raise ValueError("已有主稿须为与所选文稿格式一致的 .tex 或 .md 文件。")
    workspace = workspace.absolute()
    manuscript = workspace / relative
    _manuscript_bytes(workspace, manuscript)
    return manuscript


def manuscript_digest(workspace: Path, manuscript: Path) -> str:
    return hashlib.sha256(_manuscript_bytes(workspace, manuscript)).hexdigest()


def preserve_original(manuscript: Path, workspace: Path, pipeline_dir: Path) -> tuple[str, str]:
    """Keep the exact submitted bytes, including BOM and original line endings."""
    data = _manuscript_bytes(workspace, manuscript)
    target = pipeline_dir / "original" / manuscript.name
    _check_path(workspace, target.parent, create_dirs=True)
    try:
        with target.open("xb") as out:
            out.write(data)
    except FileExistsError as exc:
        raise ValueError("已有同名原稿备份，已停止以避免覆盖。") from exc
    except OSError as exc:
        raise ValueError("无法保存原稿备份，请检查工作区权限和剩余空间。") from exc
    digest = hashlib.sha256(data).hexdigest()
    if manuscript_digest(workspace, target) != digest or manuscript_digest(workspace, manuscript) != digest:
        raise ValueError("原稿备份与当前主稿内容不一致，请核对版本。")
    return str(target), digest


def _digests(workspace: Path, names: list[str], excluded: Path, *, figures: bool) -> dict[str, str]:
    digests = {}
    for name in names:
        relative = _relative_name(name)
        target = workspace / relative
        if figures:
            if _in_runs(relative) or target.suffix.lower() not in FIGURE_SUFFIXES or target == excluded:
                raise ValueError(f"请指定有效的论文图文件，不得使用主稿 PDF 或运行目录中的文件：{name}")
        elif target == excluded or (_in_runs(relative) and not target.is_relative_to(excluded.parent)):
            raise ValueError(f"不得将实验凭据本身或其他轮次的运行文件作为实验依据：{name}")
        _check_path(workspace, target)
        try:
            with target.open("rb") as stream:
                digests[relative.as_posix()] = hashlib.file_digest(stream, "sha256").hexdigest()
        except OSError as exc:
            raise ValueError(f"无法读取文件：{name}") from exc
    return digests


def asset_digests(workspace: Path, manuscript: Path, figures: list[str]) -> dict[str, str]:
    if not isinstance(figures, list):
        raise ValueError("请提供论文实际使用的图文件清单 figures，无图时填空数组。")
    return _digests(workspace, figures, manuscript.with_suffix(".pdf"), figures=True)


def evidence_digests(code: Path, names: list[str], receipt: Path) -> dict[str, str]:
    if not isinstance(names, list) or not names:
        raise ValueError("请至少提供一个可核验的原始实验依据文件。")
    return _digests(code, names, receipt, figures=False)
