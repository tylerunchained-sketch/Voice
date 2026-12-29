import ctypes
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from voice import win_process
from voice.win_process import SingleInstance, WindowsJob


def wait_for(condition, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.015)
    raise AssertionError("Timed out waiting for condition")


class WindowsProcessTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_single_instance_publishes_raise_event_and_releases_mutex(self):
        key = f"Local\\VoiceTest_{uuid.uuid4().hex}"
        with SingleInstance(key, key + "_raise") as first:
            self.assertTrue(first.primary)
            with SingleInstance(key, key + "_raise") as second:
                self.assertFalse(second.primary)
                self.assertTrue(second.raise_event_present)
                self.assertTrue(second.request_raise())
                self.assertTrue(first.take_raise_request())
                self.assertFalse(first.take_raise_request())
        with SingleInstance(key, key + "_raise") as next_instance:
            self.assertTrue(next_instance.primary)

    def test_profile_specific_raise_never_opens_another_copy(self):
        base = f"Local\\VoiceProfileTest_{uuid.uuid4().hex}"
        with patch.object(win_process, "MUTEX_NAME", base), patch.object(win_process, "RAISE_EVENT_NAME", base + "_UI"):
            with SingleInstance.for_profile("Example") as first:
                self.assertTrue(first.primary)
                with SingleInstance.for_profile("example") as same:
                    self.assertFalse(same.primary)
                    self.assertTrue(same.raise_event_present)
                    same.request_raise()
                    self.assertTrue(first.take_raise_request())
                for name in ("", "another"):
                    with SingleInstance.for_profile(name) as different:
                        self.assertFalse(different.primary)
                        self.assertFalse(different.raise_event_present)
                        different.request_raise()
                        self.assertFalse(first.take_raise_request())

    def test_process_working_directory_combined_log_and_exit(self):
        job = WindowsJob()
        self.addCleanup(job.close)
        logfile = self.folder / "child.log"
        logfile.write_bytes(b"existing\n")
        with logfile.open("ab") as log:
            proc = job.spawn(
                [sys.executable, "-c",
                 "import os,sys; print(os.getcwd()); print('stderr output', file=sys.stderr); sys.exit(12)"],
                cwd=self.folder, log=log,
            )
            self.addCleanup(proc.close)
            self.assertEqual(proc.log_offset, len(b"existing\n"))
            self.assertEqual(proc.wait(3), 12)
            self.assertEqual(proc.poll(), 12)
        data = logfile.read_text(encoding="utf-8")
        self.assertIn(str(self.folder), data)
        self.assertIn("stderr output", data)

    def test_spawn_sets_creation_flags_with_optional_priority(self):
        job = WindowsJob()
        self.addCleanup(job.close)
        default_flags = win_process.CREATE_NO_WINDOW | win_process.EXTENDED_STARTUPINFO_PRESENT
        above_normal = win_process.ABOVE_NORMAL_PRIORITY_CLASS
        self.assertEqual(above_normal, 0x00008000)
        with patch.object(win_process, "_create_process", return_value=True) as create:
            job.spawn([sys.executable], cwd=self.folder)
            self.assertEqual(create.call_args.args[5], default_flags)
            job.spawn([sys.executable], cwd=self.folder, priority_class=above_normal)
            self.assertEqual(create.call_args.args[5], default_flags | above_normal)

    def test_job_close_reaps_inert_process_and_descendant(self):
        job = WindowsJob()
        self.addCleanup(job.close)
        pidfile = self.folder / "grandchild.pid"
        command = (
            "from pathlib import Path; import sys,subprocess,time; "
            "p=subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
            "Path(sys.argv[1]).write_text(str(p.pid)); time.sleep(30)"
        )
        proc = job.spawn([sys.executable, "-c", command, pidfile], cwd=self.folder)
        self.addCleanup(proc.close)
        wait_for(lambda: pidfile.exists() and pidfile.stat().st_size)
        self.assertIsNone(proc.poll())
        with self.assertRaises(subprocess.TimeoutExpired):
            proc.wait(0.02)

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_ulong)
        kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
        child = kernel.OpenProcess(0x00100000, False, int(pidfile.read_text()))
        self.assertTrue(child)
        self.addCleanup(kernel.CloseHandle, child)
        job.close()
        self.assertIsInstance(proc.wait(3), int)
        self.assertEqual(kernel.WaitForSingleObject(child, 3000), 0)

    def test_job_timeout_can_be_retried_without_affecting_other_job(self):
        job, other = WindowsJob(), WindowsJob()
        for owner in (job, other):
            self.addCleanup(owner.close)
        command = [sys.executable, "-c", "import time; time.sleep(30)"]
        proc, unrelated = (owner.spawn(command, cwd=self.folder) for owner in (job, other))
        for child in (proc, unrelated):
            self.addCleanup(child.close)
        with patch.object(win_process, "_wait_signaled", return_value=False):
            with self.assertRaises(TimeoutError):
                job.terminate_and_wait(0)
        job.terminate_and_wait(3)
        self.assertIsInstance(proc.poll(), int)
        self.assertIsNone(unrelated.poll())
        other.terminate_and_wait(3)
        self.assertIsInstance(unrelated.poll(), int)

    def test_suspended_process_runs_only_after_job_adoption(self):
        marker = self.folder / "started"
        job = WindowsJob()
        self.addCleanup(job.close)
        proc = subprocess.Popen(
            [sys.executable, "-c", "import sys,time; open(sys.argv[1], 'w').close(); time.sleep(30)", str(marker)],
            creationflags=win_process.CREATE_SUSPENDED | win_process.CREATE_NO_WINDOW,
        )
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        time.sleep(0.2)
        self.assertFalse(marker.exists())
        job.adopt_suspended(proc.pid)
        wait_for(marker.exists)
        job.close()
        self.assertIsInstance(proc.wait(3), int)
        with self.assertRaises(RuntimeError):
            job.adopt_suspended(proc.pid)

    def test_process_terminate_and_spawn_failure_cleanup(self):
        job = WindowsJob()
        self.addCleanup(job.close)
        with self.assertRaises(OSError):
            job.spawn([self.folder / "missing.exe"], cwd=self.folder)
        proc = job.spawn([sys.executable, "-c", "import time; time.sleep(30)"], cwd=self.folder)
        self.addCleanup(proc.close)
        proc.terminate()
        self.assertEqual(proc.wait(3), 1)
        proc.close()
        job.close()
