"""Deterministic output isolation, assumption audit, Git scope audit, and local verification gate."""
from __future__ import annotations

from collections.abc import Callable
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import threading
import time

from .storage import atomic_write
from .telemetry import utc_now


DEFAULT_VERIFY_TIMEOUT_SECONDS = 120
MAX_VERIFY_OUTPUT_BYTES = 16 * 1024 * 1024

QUARANTINE_POLICY_NOTICE = (
    "MAIN_AGENT_DO_NOT_READ: Do not read quarantine files in the main conversation. "
    "Spawn an ephemeral research subagent (or pass allow_raw=true inside one) ONLY when "
    "verification_report.all_passed is false or the user explicitly asks about derivation details."
)

UNSTRUCTURED_NOTICE = (
    "Subagent omitted <DELIVERY_SUMMARY_JSON>. Raw response is quarantined on disk to prevent "
    "context pollution. Rely on scope_audit and verification_report first; use an isolated "
    "research subagent ONLY if deeper inspection is needed."
)

FORMAT_REPAIR_PROMPT = (
    "Formatting check only — do NOT edit any files or execute any commands.\n"
    "Output ONLY a valid <DELIVERY_SUMMARY_JSON>...</DELIVERY_SUMMARY_JSON> block summarizing the work "
    "completed in your immediately preceding turn, using plain human language (no symbolic formulas or code blocks):\n"
    "<DELIVERY_SUMMARY_JSON>\n"
    "{\n"
    '  "summary": "Plain-language summary of what was completed and key factual metrics (<= 240 chars).",\n'
    '  "assumption_changes": ["Every altered, narrowed, mocked, or added assumption/parameter; [] if none."],\n'
    '  "changed_files": ["relative/path/to/modified_file"],\n'
    '  "self_check": "Short factual note on commands/tests you ran and pass/fail counts (<= 160 chars).",\n'
    '  "open_risks": ["Any unverified edge cases or limitations; [] if none."]\n'
    "}\n"
    "</DELIVERY_SUMMARY_JSON>"
)

_DELIVERY_TAG_RE = re.compile(
    r"<DELIVERY_SUMMARY_JSON>\s*([\s\S]*?)\s*</DELIVERY_SUMMARY_JSON>",
    re.IGNORECASE,
)
_DERIVATION_TAG_RE = re.compile(r"</?DERIVATION_LOG>", re.IGNORECASE)
_FENCED_BLOCK_RE = re.compile(r"^```(?:json)?\s*([\s\S]*?)\s*```$", re.IGNORECASE)
_TRAILING_FENCE_RE = re.compile(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```\s*$", re.IGNORECASE)
_CODE_BLOCK_RE = re.compile(r"```[\s\S]*?```")
_WHITESPACE_RE = re.compile(r"\s+")
_SAFE_TOKEN_RE = re.compile(r"[^a-zA-Z0-9._-]")


def to_string_list(val) -> list[str]:
    if isinstance(val, list):
        return [str(x).strip() for x in val if x is not None and str(x).strip()]
    if isinstance(val, str):
        lines = [line.strip() for line in val.splitlines() if line.strip()]
        return lines
    return []


def normalize_rel_path(raw: str | None) -> str:
    if not raw:
        return ""
    text = str(raw).strip().replace("\\", "/")
    text = re.sub(r"^\./+", "", text)
    text = re.sub(r"/+$", "", text)
    return text


def safe_file_token(raw: str | None) -> str:
    cleaned = _SAFE_TOKEN_RE.sub("_", str(raw or "latest"))
    return cleaned[:80] or "latest"


def compile_prompt_with_contract(
    prompt: str,
    *,
    baseline_assumptions: list[str] | None = None,
    allowed_paths: list[str] | None = None,
    verification_commands: list[str] | None = None,
    enabled: bool = True,
) -> tuple[str, bool]:
    raw_prompt = str(prompt or "")
    if not enabled or re.search(r"<DELIVERY_SUMMARY_JSON>", raw_prompt, re.IGNORECASE):
        return raw_prompt, False

    assumptions = to_string_list(baseline_assumptions)
    paths = to_string_list(allowed_paths)
    cmds = to_string_list(verification_commands)

    sections = [raw_prompt.rstrip()]
    if assumptions:
        sections.append(
            "## Baseline Assumptions & Constraints (Must Preserve or Report)\n"
            + "\n".join(f"{idx}. {item}" for idx, item in enumerate(assumptions, 1))
        )
    if paths:
        sections.append(
            "## Expected File Scope\n"
            + "\n".join(f"- `{item}`" for item in paths)
        )
    if cmds:
        sections.append(
            "## Independent Local Verification Commands\n"
            + "\n".join(f"- `{item}`" for item in cmds)
        )

    sections.append(
        "## Mandatory Output Isolation Protocol\n"
        "An automated local firewall parses your final message: everything outside `<DELIVERY_SUMMARY_JSON>` "
        "is saved to an isolated archive on disk and NEVER shown to the calling coordinator.\n"
        "1. Write all detailed reasoning, derivations, formal notation, and step-by-step notes inside "
        "`<DERIVATION_LOG> ... </DERIVATION_LOG>`.\n"
        "2. At the VERY END of your final response, output a valid JSON object inside "
        "`<DELIVERY_SUMMARY_JSON> ... </DELIVERY_SUMMARY_JSON>` using plain, direct human language "
        "(NO symbolic formulas or multi-line code blocks inside JSON values):\n"
        "<DELIVERY_SUMMARY_JSON>\n"
        "{\n"
        '  "summary": "Plain-language summary of what was completed and key factual metrics (<= 240 chars).",\n'
        '  "assumption_changes": [\n'
        '    "Every baseline assumption, parameter value, boundary condition, environment/network rule, or scope item you narrowed, modified, mocked, or added; [] ONLY if zero assumptions were changed or added."\n'
        "  ],\n"
        '  "changed_files": ["relative/path/to/modified_file"],\n'
        '  "self_check": "Short factual note on commands/tests you ran and pass/fail counts (<= 160 chars).",\n'
        '  "open_risks": ["Any unverified edge cases or limitations; [] if none."]\n'
        "}\n"
        "</DELIVERY_SUMMARY_JSON>"
    )
    return "\n\n".join(sections), True


def _clean_plain_string(val, max_chars: int) -> str:
    if val is None:
        return ""
    text = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
    text = _CODE_BLOCK_RE.sub("[code omitted]", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if len(text) > max_chars:
        return text[: max(0, max_chars - 1)] + "…"
    return text


def _clean_assumption_item(item, max_chars: int) -> str:
    if isinstance(item, str):
        return _clean_plain_string(item, max_chars)
    if isinstance(item, dict):
        ident = item.get("id") or item.get("assumption_id") or item.get("name") or ""
        body = (
            item.get("change")
            or item.get("actual_used")
            or item.get("actual_text")
            or item.get("detail")
            or item.get("description")
            or json.dumps(item, ensure_ascii=False)
        )
        return _clean_plain_string(f"{ident}: {body}" if ident else body, max_chars)
    return _clean_plain_string(str(item or ""), max_chars)


def sanitize_summary_object(obj: dict) -> dict:
    raw_assumptions = obj.get("assumption_changes")
    if not isinstance(raw_assumptions, list):
        if isinstance(obj.get("assumption_diff"), list):
            raw_assumptions = obj["assumption_diff"]
        elif isinstance(raw_assumptions, str) and raw_assumptions.strip():
            raw_assumptions = [raw_assumptions]
        else:
            raw_assumptions = []

    raw_files = obj.get("changed_files")
    if not isinstance(raw_files, list):
        raw_files = obj.get("claimed_files") if isinstance(obj.get("claimed_files"), list) else []

    raw_risks = obj.get("open_risks")
    if not isinstance(raw_risks, list):
        if isinstance(obj.get("residual_risks"), list):
            raw_risks = obj["residual_risks"]
        elif isinstance(raw_risks, str) and raw_risks.strip():
            raw_risks = [raw_risks]
        else:
            raw_risks = []

    raw_summary = obj.get("summary")
    if isinstance(raw_summary, str):
        summary_text = raw_summary
    elif isinstance(raw_summary, dict):
        summary_text = raw_summary.get("headline") or json.dumps(raw_summary, ensure_ascii=False)
    else:
        summary_ir = obj.get("summary_ir") if isinstance(obj.get("summary_ir"), dict) else {}
        summary_text = summary_ir.get("headline") or obj.get("headline") or ""

    return {
        "summary": _clean_plain_string(summary_text, 320),
        "assumption_changes": [
            cleaned
            for x in raw_assumptions[:8]
            if (cleaned := _clean_assumption_item(x, 200))
        ],
        "changed_files": [
            cleaned
            for f in raw_files[:40]
            if (cleaned := _clean_plain_string(normalize_rel_path(str(f)), 180))
        ],
        "self_check": _clean_plain_string(obj.get("self_check") or "", 220),
        "open_risks": [
            cleaned
            for r in raw_risks[:6]
            if (cleaned := _clean_assumption_item(r, 180))
        ],
    }


def _try_parse_json_candidate(raw_candidate: str | None) -> dict | None:
    if not raw_candidate or not isinstance(raw_candidate, str):
        return None
    cleaned = raw_candidate.strip()
    m = _FENCED_BLOCK_RE.match(cleaned)
    if m:
        cleaned = m.group(1).strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except (ValueError, TypeError):
        pass
    return None


def extract_and_sanitize_message(raw_message: str | None) -> dict:
    full_text = str(raw_message or "")
    if not full_text.strip():
        return {"parsed_ok": False, "delivery_summary": None, "derivation_text": ""}

    matches = list(_DELIVERY_TAG_RE.finditer(full_text))
    if matches:
        last_match = matches[-1]
        parsed = _try_parse_json_candidate(last_match.group(1))
        remainder = _DERIVATION_TAG_RE.sub(
            "",
            full_text[: last_match.start()] + full_text[last_match.end() :],
        ).strip()
        if parsed is not None:
            return {
                "parsed_ok": True,
                "delivery_summary": sanitize_summary_object(parsed),
                "derivation_text": remainder,
            }

    trailing = _TRAILING_FENCE_RE.search(full_text)
    if trailing:
        parsed = _try_parse_json_candidate(trailing.group(1))
        if parsed is not None and (
            "summary" in parsed or "assumption_changes" in parsed or "assumption_diff" in parsed
        ):
            remainder = _DERIVATION_TAG_RE.sub("", full_text[: trailing.start()]).strip()
            return {
                "parsed_ok": True,
                "delivery_summary": sanitize_summary_object(parsed),
                "derivation_text": remainder,
            }

    return {
        "parsed_ok": False,
        "delivery_summary": None,
        "derivation_text": _DERIVATION_TAG_RE.sub("", full_text).strip(),
    }


def capture_git_snapshot(cwd: str | Path | None) -> dict | None:
    if not cwd:
        return None
    root = Path(cwd)
    if not root.is_dir():
        return None
    kwargs: dict = {
        "capture_output": True,
        "timeout": 8,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        # Listing index entries and names avoids running a repository's content filters.
        # The pathspec also limits a nested workspace to its own subtree.
        res = subprocess.run([
            "git", "--no-pager", "--no-optional-locks", "-c", "core.fsmonitor=false",
            "-c", "core.untrackedCache=false", "-c", "submodule.recurse=false", "-C", str(root),
            "ls-files", "--cached", "--others", "--exclude-standard", "--stage", "-t", "-z", "--", ".",
        ], **kwargs)
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None

    files = {}
    checked_dirs = {root: True}
    for record in res.stdout.split(b"\0"):
        if not record:
            continue
        if record.startswith(b"? "):
            index_info, name = b"?", record[2:]
        else:
            index_info, _, name = record.partition(b"\t")
        rel = Path(os.fsdecode(name))
        if not rel.parts or rel.anchor or ".." in rel.parts:
            continue
        # A tracked directory can have been replaced with a symlink or junction.
        # Do not traverse such a parent to collect metadata from outside the workspace.
        parent = root
        for part in rel.parts[:-1]:
            parent = parent / part
            if parent not in checked_dirs:
                try:
                    entry = parent.lstat()
                    checked_dirs[parent] = stat.S_ISDIR(entry.st_mode) and not (
                        getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    )
                except OSError:
                    checked_dirs[parent] = False
            if not checked_dirs[parent]:
                break
        metadata = None
        if checked_dirs[parent]:
            try:
                entry = (root / rel).lstat()
                metadata = (entry.st_mode, entry.st_size, entry.st_mtime_ns)
            except OSError:
                pass
        files[rel.as_posix()] = (index_info.decode("ascii"), metadata)
    return {"captured_at": utc_now(), "files": files}


def _is_path_within_allowed(rel_path: str, allowed_paths: list[str]) -> bool:
    norm_file = normalize_rel_path(rel_path).lower()
    for raw_allowed in allowed_paths:
        norm_allowed = normalize_rel_path(raw_allowed).lower()
        if not norm_allowed:
            continue
        if norm_file == norm_allowed or norm_file.startswith(norm_allowed + "/"):
            return True
    return False


def compute_scope_audit(
    cwd: str | Path | None,
    git_before: dict | None,
    claimed_files: list[str] | None = None,
    allowed_paths: list[str] | None = None,
) -> dict:
    current = capture_git_snapshot(cwd)
    before_files = git_before.get("files") if isinstance(git_before, dict) and isinstance(git_before.get("files"), dict) else None
    if current is None:
        return {
            "git_available": False,
            "baseline_captured_before_dispatch": bool(before_files is not None),
            "actual_changed_files": [],
            "unclaimed_changes": [],
            "out_of_scope_files": [],
        }

    actual_changed: list[str] = []
    if before_files is not None:
        after_files = current["files"]
        actual_changed = sorted(
            path for path in before_files.keys() | after_files.keys()
            if before_files.get(path) != after_files.get(path)
        )
    claimed_set = {normalize_rel_path(f).lower() for f in (claimed_files or []) if normalize_rel_path(f)}
    unclaimed = [f for f in actual_changed if f.lower() not in claimed_set]
    clean_allowed = to_string_list(allowed_paths)
    out_of_scope = (
        [f for f in actual_changed if not _is_path_within_allowed(f, clean_allowed)]
        if clean_allowed
        else []
    )
    return {
        "git_available": True,
        "baseline_captured_before_dispatch": bool(before_files is not None),
        "actual_changed_files": actual_changed[:60],
        "unclaimed_changes": unclaimed[:40],
        "out_of_scope_files": out_of_scope[:40],
    }


def _kill_proc_tree(proc: subprocess.Popen):
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass
    else:
        try:
            import signal
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=3)
    except (subprocess.TimeoutExpired, OSError):
        pass


def run_verification_gate(
    *,
    cwd: str | Path | None,
    verification_commands: list[str] | None,
    quarantine_dir: Path,
    timeout_seconds: int = DEFAULT_VERIFY_TIMEOUT_SECONDS,
    cancel_event: threading.Event | None = None,
    before_command: Callable[[], None] | None = None,
) -> dict:
    cmds = to_string_list(verification_commands)
    if not cmds:
        return {
            "configured": False,
            "all_passed": None,
            "checks": [],
            "quarantined_log_path": None,
        }

    log_path = _quarantine_target(quarantine_dir, "verification.log")
    quarantine_dir.mkdir(parents=True, exist_ok=True)
    run_cwd = str(Path(cwd)) if cwd and Path(cwd).is_dir() else os.getcwd()
    timeout_s = max(5, min(300, int(timeout_seconds or DEFAULT_VERIFY_TIMEOUT_SECONDS)))

    log_chunks: list[str] = []
    checks: list[dict] = []

    for command in cmds:
        if cancel_event and cancel_event.is_set():
            checks.append({
                "command": command,
                "exit_code": -1,
                "timed_out": False,
                "passed": False,
                "duration_ms": 0,
            })
            log_chunks.append(f"=== COMMAND: {command} ===\nCANCELLED before execution.\n")
            continue

        t0 = time.monotonic()
        argv = (
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command]
            if os.name == "nt"
            else ["/bin/sh", "-lc", command]
        )
        kwargs: dict = {
            "cwd": run_cwd,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
        }
        if os.name == "nt":
            kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
        else:
            kwargs["start_new_session"] = True

        stdout_text = ""
        stderr_text = ""
        spawn_error = ""
        timed_out = False
        exit_code = 1
        if before_command is not None:
            before_command()
        try:
            proc = subprocess.Popen(argv, **kwargs)
            out_buf: list[bytes] = []
            err_buf: list[bytes] = []

            def _drain(stream, target_list: list[bytes]):
                collected = 0
                try:
                    while True:
                        chunk = stream.read(4096)
                        if not chunk:
                            break
                        if collected < MAX_VERIFY_OUTPUT_BYTES:
                            take = chunk[: MAX_VERIFY_OUTPUT_BYTES - collected]
                            target_list.append(take)
                            collected += len(take)
                except (OSError, ValueError):
                    pass
                finally:
                    try:
                        stream.close()
                    except OSError:
                        pass

            t_out = threading.Thread(target=_drain, args=(proc.stdout, out_buf), daemon=True)
            t_err = threading.Thread(target=_drain, args=(proc.stderr, err_buf), daemon=True)
            t_out.start()
            t_err.start()

            deadline = time.monotonic() + timeout_s
            while proc.poll() is None:
                if cancel_event and cancel_event.is_set():
                    _kill_proc_tree(proc)
                    spawn_error = "Cancelled"
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    _kill_proc_tree(proc)
                    break
                time.sleep(0.05)
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                _kill_proc_tree(proc)
            t_out.join(timeout=2.0)
            t_err.join(timeout=2.0)
            stdout_text = b"".join(out_buf).decode("utf-8", errors="replace")
            stderr_text = b"".join(err_buf).decode("utf-8", errors="replace")
            if timed_out:
                exit_code = 124
            elif proc.returncode is not None:
                exit_code = int(proc.returncode)
        except OSError as exc:
            spawn_error = str(exc)
            exit_code = 1

        duration_ms = round((time.monotonic() - t0) * 1000)
        passed = exit_code == 0 and not timed_out and not spawn_error
        log_chunks.append(
            f"=== COMMAND: {command} ===\n"
            f"exit_code={exit_code} timed_out={timed_out} duration_ms={duration_ms}\n"
            + (f"spawn_error={spawn_error}\n" if spawn_error else "")
            + f"--- STDOUT ---\n{stdout_text}\n"
            + f"--- STDERR ---\n{stderr_text}\n"
        )
        checks.append({
            "command": command,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "passed": passed,
            "duration_ms": duration_ms,
        })

    try:
        write_quarantine_file(quarantine_dir, log_path.name, "\n".join(log_chunks))
    except OSError:
        pass

    return {
        "configured": True,
        "all_passed": all(c["passed"] for c in checks),
        "checks": checks,
        "quarantined_log_path": str(log_path),
    }


def _quarantine_target(quarantine_dir: Path, filename: str) -> Path:
    if filename in ("", ".", "..") or Path(filename).name != filename:
        raise ValueError("隔离文件名无效。")
    target = quarantine_dir / filename
    for path in (*reversed(quarantine_dir.parents), quarantine_dir, target):
        try:
            entry = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(entry.st_mode) or getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("隔离目录及文件不能使用符号链接或重解析点。")
    return target


def write_quarantine_file(quarantine_dir: Path, filename: str, content: str | bytes | bytearray) -> str:
    target = _quarantine_target(quarantine_dir, filename)
    atomic_write(target, content.encode("utf-8") if isinstance(content, str) else content)
    return str(target)


def save_quarantine_contract(quarantine_dir: Path, data: dict) -> str:
    target = _quarantine_target(quarantine_dir, "contract.json")
    existing: dict = {}
    if target.exists():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (ValueError, OSError, UnicodeError):
            existing = {}
    merged = {**existing, **data, "updated_at": utc_now()}
    atomic_write(target, json.dumps(merged, ensure_ascii=False, indent=2).encode("utf-8"))
    return str(target)


def cleanup_managed_quarantine(quarantine_root: Path, run_ids: list[str]):
    """Remove quarantine folders only when strictly contained inside Agent Switch's managed root."""
    try:
        root_resolved = quarantine_root.resolve()
    except OSError:
        return
    for rid in run_ids:
        token = safe_file_token(rid)
        if not token:
            continue
        candidate = (root_resolved / token).resolve()
        try:
            if candidate != root_resolved and candidate.is_relative_to(root_resolved) and candidate.is_dir():
                shutil.rmtree(candidate, ignore_errors=True)
        except (OSError, ValueError):
            pass
