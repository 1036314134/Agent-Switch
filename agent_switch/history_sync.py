"""Incremental discovery of local client usage while the dashboard or tray is running."""

import sqlite3
import threading
import time
from pathlib import Path

from .codex_history import codex_session_files
from .telemetry import utc_now


class HistorySync:
    def __init__(self, telemetry, codex_home, gemini_home, stop, interval=30, *, extra_codex_homes=(), extra_gemini_homes=()):
        self.telemetry = telemetry
        self.codex_home = Path(codex_home)
        homes = []
        seen_homes = set()
        for raw in (codex_home, *extra_codex_homes):
            if not raw:
                continue
            resolved = Path(raw).expanduser().resolve()
            if resolved not in seen_homes:
                seen_homes.add(resolved)
                homes.append(Path(raw))
        self.codex_homes = homes or [Path(codex_home)]
        self.gemini_home = Path(gemini_home)
        self.gemini_homes = tuple(dict.fromkeys([self.gemini_home, *map(Path, extra_gemini_homes)]))
        self.stop = stop
        self.interval = interval
        self.wake = threading.Event()
        self.lock = threading.Lock()
        self.thread = None
        self.seen = {}
        self.status = dict(phase="waiting", processed=0, files=0, errors=0, malformed=0,
                           codex_files=0, antigravity_files=0, last_completed=None)

    def snapshot(self):
        with self.lock:
            return dict(self.status)

    def start(self):
        self.thread = threading.Thread(target=self._run, name="usage-history", daemon=True)
        self.thread.start()

    def request(self):
        with self.lock:
            if self.status["phase"] != "scanning":
                self.wake.set()
                self.status["phase"] = "waiting"
            return dict(self.status)

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.thread:
            self.thread.join()

    def _update(self, **changes):
        with self.lock:
            self.status.update(changes)

    def _scan_file(self, source, path):
        try:
            stat = path.stat()
            signature = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
            if self.seen.get(path) == signature:
                return
            if source == "codex":
                result = self.telemetry.import_codex(path, stop=self.stop)
            else:
                result = self.telemetry.import_antigravity(path)
            self.seen[path] = signature
            if result["malformed"]:
                with self.lock:
                    self.status["malformed"] += result["malformed"]
        except FileNotFoundError:
            pass  # The client can move a session to its archive while scanning.
        except (OSError, ValueError, sqlite3.Error):
            with self.lock:
                self.status["errors"] += 1

    def _scan(self):
        self._update(phase="scanning", files=0, processed=0, errors=0, malformed=0)
        codex_files = []
        seen_paths = set()
        for home in self.codex_homes:
            for file in codex_session_files(home):
                if file not in seen_paths:
                    seen_paths.add(file)
                    codex_files.append(file)
        agy_files = [file for home in self.gemini_homes for client in ("antigravity", "antigravity-cli")
                     for file in (home / client / "brain").glob("*/.system_generated/logs/transcript_full.jsonl")]
        files = [("antigravity", p) for p in agy_files] + [("codex", p) for p in codex_files]
        self._update(files=len(files), antigravity_files=len(agy_files), codex_files=len(codex_files))
        # Recent calls must still arrive during a long first import of compressed archives.
        next_live_check = time.monotonic() + self.interval
        for index, (source, path) in enumerate(files, 1):
            if self.stop.is_set():
                return
            self._scan_file(source, path)
            self._update(processed=index)
            if time.monotonic() >= next_live_check:
                since = time.time() - self.interval * 2
                for home in self.codex_homes:
                    sessions_dir = home / "sessions"
                    if not sessions_dir.is_dir():
                        continue
                    for active in sessions_dir.rglob("*.jsonl"):
                        if self.stop.is_set():
                            return
                        try:
                            if active.stat().st_mtime >= since:
                                self._scan_file("codex", active)
                        except OSError:
                            continue
                next_live_check = time.monotonic() + self.interval
        self._update(phase="idle", last_completed=utc_now())

    def _run(self):
        while not self.stop.is_set():
            self.wake.clear()
            try:
                self._scan()
            except Exception:
                # Keep the worker alive and expose failure without private log contents.
                self._update(phase="error", errors=self.snapshot()["errors"] + 1)
            if not self.stop.is_set():
                self.wake.wait(self.interval)
