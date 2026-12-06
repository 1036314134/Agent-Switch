"""Keep a finished Windows console readable without keeping its Codex process or key."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import time
import uuid


READBACK_ARG = "--agent-switch-console-readback"


def _event_name(token):
    return "Local\\AgentSwitch-ConsoleReadback-" + token


def _worker_command(pid, token):
    if getattr(sys, "frozen", False):
        return [sys.executable, READBACK_ARG, str(pid), token]
    # A Windows venv redirector starts a second process with its own console.
    # The base interpreter runs this stdlib-only worker directly while detached.
    return [sys._base_executable, "-I", "-S", str(Path(__file__).resolve()), str(pid), token]


def retain_console(pid: int) -> subprocess.Popen | None:
    """Attach an idle sibling before terminating the CLI tree. Never opens a new window."""
    if os.name != "nt" or not pid:
        return None
    import _overlapped
    import _winapi

    token = uuid.uuid4().hex
    event = None
    worker = None
    try:
        event = _overlapped.CreateEvent(None, True, False, _event_name(token))
        env = {key: value for key, value in os.environ.items()
               if key.upper() in {"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "SYSTEMDRIVE"}}
        worker = subprocess.Popen(
            _worker_command(pid, token), cwd=Path(sys.executable).parent, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, creationflags=subprocess.DETACHED_PROCESS,
        )
        # The window can close between detecting the last message and starting this helper.
        if _winapi.WaitForMultipleObjects([event, int(worker._handle)], False, 3500) == _winapi.WAIT_OBJECT_0:
            return worker
    except OSError:
        pass
    finally:
        if event is not None:
            _winapi.CloseHandle(event)
    if worker and worker.poll() is None:
        worker.kill()
        worker.wait()
    return None


def _parents(kernel):
    import ctypes as c
    import _winapi

    class Entry(c.Structure):
        _fields_ = [("size", c.c_ulong), ("usage", c.c_ulong), ("pid", c.c_ulong),
                    ("heap", c.c_size_t), ("module", c.c_ulong), ("threads", c.c_ulong),
                    ("parent", c.c_ulong), ("priority", c.c_long), ("flags", c.c_ulong),
                    ("name", c.c_wchar * 260)]

    kernel.CreateToolhelp32Snapshot.restype = c.c_void_p
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if snapshot == c.c_void_p(-1).value:
        raise c.WinError(c.get_last_error())
    try:
        row = Entry()
        row.size = c.sizeof(row)
        parents = {}
        present = kernel.Process32FirstW(c.c_void_p(snapshot), c.byref(row))
        while present:
            parents[row.pid] = row.parent
            present = kernel.Process32NextW(c.c_void_p(snapshot), c.byref(row))
        if c.get_last_error() != 18:  # ERROR_NO_MORE_FILES
            raise c.WinError(c.get_last_error())
        return parents
    finally:
        _winapi.CloseHandle(snapshot)


def _created(kernel, handle):
    import ctypes as c

    stamp, end, system, user = (c.c_ulonglong() for _ in range(4))
    if not kernel.GetProcessTimes(c.c_void_p(handle), c.byref(stamp), c.byref(end), c.byref(system), c.byref(user)):
        raise c.WinError(c.get_last_error())
    return stamp.value


def _system_console_server(kernel, handle):
    import ctypes as c

    size = c.c_ulong(32768)
    buf = c.create_unicode_buffer(size.value)
    if not kernel.QueryFullProcessImageNameW(c.c_void_p(handle), 0, buf, c.byref(size)):
        raise c.WinError(c.get_last_error())
    image = Path(buf.value)
    windows = Path(os.environ["SystemRoot"])
    if image.name.lower() == "conhost.exe":
        return image.parent in (windows / "System32", windows / "SysWOW64")
    if image.name.lower() in ("openconsole.exe", "windowsterminal.exe"):
        apps = Path(os.environ.get("ProgramFiles", str(windows.parent / "Program Files"))) / "WindowsApps"
        return image.is_relative_to(windows / "SystemApps") or image.is_relative_to(apps)
    return False


def _stop_clients(proc):
    """Retain the console server; stop only pinned descendants of the dispatched CLI."""
    import ctypes as c
    import _winapi

    kernel = c.WinDLL("kernel32", use_last_error=True)
    handles = {proc.pid: int(proc._handle)}
    births = {proc.pid: _created(kernel, handles[proc.pid])}
    servers = {}
    deadline = time.monotonic() + 5
    try:
        # Retained handles prevent PID reuse throughout shutdown. Re-snapshot parentage after
        # opening each generation and reject children older than the parent (stale parent PID).
        # Once their pinned parents are stopped, one more snapshot catches children born in flight.
        while True:
            if time.monotonic() >= deadline:
                raise OSError("Codex 客户端进程树未稳定，改用常规退出。")
            parents = _parents(kernel)
            candidates = {pid: parent for pid, parent in parents.items()
                          if parent in handles and pid not in handles and pid not in servers}
            pending = {}
            old_count = len(handles)
            try:
                for pid in candidates:
                    try:
                        pending[pid] = _winapi.OpenProcess(0x1000 | _winapi.SYNCHRONIZE | 1, False, pid)
                    except OSError as exc:
                        if exc.winerror not in (5, 87):  # Already exiting or gone since the snapshot.
                            raise
                        if pid in _parents(kernel):
                            raise
                verified = _parents(kernel) if pending else {}
                for pid in list(pending):
                    if verified.get(pid) == candidates[pid]:
                        birth = _created(kernel, pending[pid])
                        if birth >= births[candidates[pid]]:
                            if candidates[pid] == proc.pid and _system_console_server(kernel, pending[pid]):
                                servers[pid] = pending.pop(pid)
                                continue
                            births[pid] = birth
                            handles[pid] = pending.pop(pid)
            finally:
                for handle in pending.values():
                    _winapi.CloseHandle(handle)
            if len(handles) > old_count:
                continue  # Pin each generation, including grandchildren, before any parent exits.
            live = [h for h in handles.values() if _winapi.WaitForSingleObject(h, 0) != _winapi.WAIT_OBJECT_0]
            if not live:
                break
            for handle in live:
                try:
                    _winapi.TerminateProcess(handle, 1)
                except PermissionError:
                    if _winapi.WaitForSingleObject(handle, 0) != _winapi.WAIT_OBJECT_0:
                        raise
            for handle in live:
                if _winapi.WaitForSingleObject(handle, 3000) != _winapi.WAIT_OBJECT_0:
                    raise OSError("Codex 客户端子进程未及时退出。")
        proc.wait(timeout=1)
    except (OSError, subprocess.SubprocessError):
        from .codex_cli_runner import _kill_process_tree
        if proc.poll() is None:
            _kill_process_tree(proc)
        for pid, handle in handles.items():
            if _winapi.WaitForSingleObject(handle, 0) != _winapi.WAIT_OBJECT_0:
                try:
                    subprocess.run([str(Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"),
                                    "/T", "/F", "/PID", str(pid)], creationflags=subprocess.CREATE_NO_WINDOW,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
                except (OSError, subprocess.SubprocessError):
                    pass
                if _winapi.WaitForSingleObject(handle, 0) != _winapi.WAIT_OBJECT_0:
                    try:
                        _winapi.TerminateProcess(handle, 1)
                    except OSError:
                        pass
        raise
    finally:
        for pid, handle in handles.items():
            if pid != proc.pid:
                _winapi.CloseHandle(handle)
        for handle in servers.values():
            _winapi.CloseHandle(handle)


def finish_visible_console(proc):
    """Keep the original scrollback and release credential-bearing clients before returning."""
    worker = None
    try:
        worker = retain_console(proc.pid)
        if worker is None:
            return None
        _stop_clients(proc)
    except (OSError, subprocess.SubprocessError):
        if worker and worker.poll() is None:
            try:
                worker.kill()
                worker.wait(timeout=3)
            except (OSError, subprocess.SubprocessError):
                pass
        return None
    return worker


def readback_main(args):
    if os.name != "nt" or len(args) != 2:
        return 2
    import _overlapped
    import _winapi
    import ctypes
    import msvcrt

    pid_text, token = args
    try:
        pid = int(pid_text)
        if not 0 < pid < 0xffffffff or uuid.UUID(hex=token).hex != token:
            return 2
    except ValueError:
        return 2
    process = None
    event = None
    try:
        process = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, pid)
        if not ctypes.windll.kernel32.AttachConsole(pid):
            return 1
        event = _overlapped.CreateEvent(None, True, False, _event_name(token))
        _winapi.SetEvent(event)
        _winapi.WaitForSingleObject(process, _winapi.INFINITE)
        # The CLI used the normal scrollback buffer. Announce closure only after it stops writing.
        with open("CONOUT$", "w", encoding="utf-8") as screen:
            screen.write("\n任务已结束。按 Enter 关闭此窗口。\n")
        while msvcrt.getwch() not in ("\r", "\n", "\x03"):
            pass
        return 0
    except (OSError, KeyboardInterrupt):
        return 1
    finally:
        if event is not None:
            _winapi.CloseHandle(event)
        if process is not None:
            _winapi.CloseHandle(process)


if __name__ == "__main__":
    raise SystemExit(readback_main(sys.argv[1:]))
