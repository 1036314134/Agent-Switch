import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from agent_switch.terminal_readback import finish_visible_console, readback_main, retain_console


ENTER = r"""
import ctypes, msvcrt, os, struct, sys
k = ctypes.windll.kernel32
assert k.AttachConsole(int(sys.argv[1]))
k.CreateFileW.restype = ctypes.c_void_p
screen = k.CreateFileW('CONOUT$', 0x80000000, 3, None, 3, 0, None)
assert screen and screen != ctypes.c_void_p(-1).value
try:
    buffer = ctypes.create_unicode_buffer(4096)
    count = ctypes.c_ulong()
    assert k.ReadConsoleOutputCharacterW(ctypes.c_void_p(screen), buffer, len(buffer), 0, ctypes.byref(count))
    assert "original terminal scrollback" in buffer[:count.value]
finally:
    k.CloseHandle(ctypes.c_void_p(screen))
with open('CONIN$', 'r+b', buffering=0) as keyboard:
    handle = ctypes.c_void_p(msvcrt.get_osfhandle(keyboard.fileno()))
    records = b''.join(struct.pack('<HxxIHHHHI', 1, down, 1, 13, 28, 13, 0) for down in (1, 0))
    written = ctypes.c_ulong()
    assert k.WriteConsoleInputW(handle, records, 2, ctypes.byref(written)) and written.value == 2
"""


@unittest.skipUnless(os.name == "nt", "Windows console readback")
class TerminalReadbackTests(unittest.TestCase):
    def cleanup_process(self, process):
        if process.poll() is None:
            process.kill()
        process.wait(timeout=10)

    def console_tree(self):
        import _winapi

        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
        grandchild = "import time;time.sleep(45)"
        branch = ("import time,sys,subprocess\n"
                  f"p=subprocess.Popen([sys.executable,'-I','-c',{grandchild!r}])\n"
                  "print(p.pid,flush=True)\ntime.sleep(45)")
        show_text = ("import time,sys,subprocess\nwith open('CONOUT$', 'w') as screen:\n"
                     "    screen.write('original terminal scrollback\\n')\n"
                     f"p=subprocess.Popen([sys.executable,'-I','-c',{branch!r}],stdout=subprocess.PIPE)\n"
                     "print(p.pid,int(p.stdout.readline()),flush=True)\ntime.sleep(45)")
        target = subprocess.Popen([sys._base_executable, "-I", "-c", show_text], stdout=subprocess.PIPE,
                                  creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=startup)
        self.addCleanup(self.cleanup_process, target)
        self.addCleanup(target.stdout.close)
        descendants = []
        for pid in target.stdout.readline().split():
            handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE | 1, False, int(pid))
            descendants.append(handle)
            self.addCleanup(_winapi.CloseHandle, handle)
            self.addCleanup(self.stop_if_live, handle)
        self.assertEqual(len(descendants), 2)
        return target, descendants

    @staticmethod
    def stop_if_live(handle):
        import _winapi
        if _winapi.WaitForSingleObject(handle, 0) != _winapi.WAIT_OBJECT_0:
            _winapi.TerminateProcess(handle, 1)
            _winapi.WaitForSingleObject(handle, 3000)

    def test_same_console_survives_target_exit_and_enter_dismisses_it(self):
        import _winapi
        target, descendants = self.console_tree()
        worker = finish_visible_console(target)
        self.assertIsNotNone(worker)
        self.addCleanup(self.cleanup_process, worker)
        self.assertIsNotNone(target.poll())
        for handle in descendants:
            self.assertEqual(_winapi.WaitForSingleObject(handle, 0), _winapi.WAIT_OBJECT_0)
        self.assertIsNone(worker.poll())
        probe = subprocess.run([sys._base_executable, "-I", "-c", ENTER, str(worker.pid)],
                               creationflags=subprocess.DETACHED_PROCESS, capture_output=True, timeout=5)
        self.assertEqual(probe.returncode, 0, probe.stderr.decode(errors="replace"))
        self.assertEqual(worker.wait(timeout=5), 0)

    def test_unavailable_readback_falls_back_to_full_owned_tree_cleanup(self):
        import _winapi
        from agent_switch.terminal_readback import _parents

        target, descendants = self.console_tree()
        calls = 0
        def fault_on_second_generation(kernel):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise OSError("snapshot interrupted")
            return _parents(kernel)
        with patch("agent_switch.terminal_readback._parents", side_effect=fault_on_second_generation):
            self.assertIsNone(finish_visible_console(target))
        self.assertIsNotNone(target.poll())
        for handle in descendants:
            self.assertEqual(_winapi.WaitForSingleObject(handle, 0), _winapi.WAIT_OBJECT_0)

    def test_detached_target_does_not_create_a_window(self):
        target = subprocess.Popen([sys._base_executable, "-I", "-c", "import time; time.sleep(45)"],
                                  creationflags=subprocess.DETACHED_PROCESS)
        self.addCleanup(self.cleanup_process, target)
        self.assertIsNone(retain_console(target.pid))

    def test_worker_does_not_inherit_provider_credentials_or_project_directory(self):
        with patch.dict(os.environ, {"AGENT_SWITCH_CODEX_PROVIDER_KEY": "test-only", "CODEX_HOME": "private"}), \
             patch("agent_switch.terminal_readback.subprocess.Popen", side_effect=OSError) as launch:
            self.assertIsNone(retain_console(os.getpid()))
        self.assertNotIn("test-only", repr(launch.call_args))
        self.assertNotIn("CODEX_HOME", launch.call_args.kwargs["env"])
        self.assertTrue(launch.call_args.kwargs["close_fds"])

    def test_private_dispatch_rejects_invalid_pid_or_token(self):
        self.assertEqual(readback_main(["0", "1" * 32]), 2)
        self.assertEqual(readback_main(["1", "unexpected"]), 2)


if __name__ == "__main__":
    unittest.main()
