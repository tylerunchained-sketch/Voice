from dataclasses import replace
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from voice.t3_integration import (
    BeforeSend, CLI, ForegroundWindow, T3ThreadMonitor, Target, ThreadInfo, UnknownDelivery,
    _composer_kind, parse_t3_url, resolve, resolve_foreground,
)


FIXTURE = r"""
import json, os, sys, time
args = sys.argv[1:]
assert "VOICE_DISCORD_TOKEN" not in os.environ and "VOICE_CHAT_API_KEY" not in os.environ
if args == ["thread", "list", "--project", ".", "--json"]:
    result = {"threads": [
        {"threadId": "older", "title": "较早", "createdAt": "2025-02-01", "status": "idle"},
        {"thread": {"id": "mcp:launch:%VOICE_TEST_ID%-!BAD!", "title": "近况", "lastActivityAt": "2026-01-01"}},
        {"id": "invalid id"}, None,
    ]}
else:
    mode = os.environ.get("VOICE_TEST_RESULT", "")
    if mode == "wait":
        time.sleep(10)
    if mode == "invalid":
        sys.stdout.buffer.write(b"not json")
        sys.exit(0)
    assert args[:3] == ["thread", "send", "--json"] and args[4:] == ["-"]
    assert args[3] == os.environ["VOICE_TEST_EXPECTED_ID"], args
    assert os.path.normcase(os.getcwd()) == os.path.normcase(os.environ["VOICE_TEST_PROJECT"])
    assert sys.stdin.buffer.read().decode("utf-8") == "中文 🌱\n%PATH%!&(x)\r\n次の行"
    result = {"threadId": args[3], "runId": "run-1", "delivery": "queued"}
    if mode == "mismatch":
        result["threadId"] = "different"
    elif mode == "bad-run":
        result["runId"] = ""
    elif mode == "bad-delivery":
        result["delivery"] = "success"
sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8-sig"))
"""


MESSAGE = "中文 🌱\n%PATH%!&(x)\r\n次の行"


THREAD_ID = "mcp:launch:%VOICE_TEST_ID%-BAD"


DESKTOP = ThreadInfo("desktop-thread", "Desktop thread", "2026-06-01")


PROJECT_B = ThreadInfo("sample-thread", "Sample thread", "2026-06-01")


WINDOW = ForegroundWindow(101, 22, "T3 Code (Beta).exe", "Voice / Desktop thread",
                          "t3code://app/#/local-env/desktop-thread", "main", (42, 101, 5))


SIDE = replace(WINDOW, composer="side", editor_id=(42, 101, 6))


def wait_for(condition, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError("Timed out waiting for condition")


class CLITests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.project = self.directory / "项目 !%&(test)"
        self.project.mkdir()
        self.fixture = self.directory / "fixture.py"
        self.fixture.write_text(FIXTURE, encoding="utf-8")
        self.launcher = self.directory / "空 格 %VOICE_TEST_ID% !bad! & (t3).cmd"
        self.launcher.write_bytes(b'@echo off\r\n@"%VOICE_TEST_PYTHON%" "%VOICE_TEST_FIXTURE%" %*\r\n')
        self.enterContext(patch.dict(os.environ, {
            "VOICE_DISCORD_TOKEN": "test-only",
            "VOICE_CHAT_API_KEY": "test-only",
            "VOICE_TEST_PYTHON": sys.executable,
            "VOICE_TEST_FIXTURE": str(self.fixture),
            "VOICE_TEST_ID": "MUST-NOT-EXPAND",
            "VOICE_TEST_EXPECTED_ID": THREAD_ID,
            "VOICE_TEST_PROJECT": str(self.project),
        }))

    def test_cmd_path_and_id_expanded_once_utf8_round_trip(self):
        cli = CLI(self.launcher)
        self.assertEqual(cli.send(Target(str(self.project), THREAD_ID), MESSAGE), "queued")
        self.assertEqual(cli.list(str(self.project)), [ThreadInfo("older", "较早", "2025-02-01", "idle")])

    def test_exe_command_and_delivery_ack(self):
        cli = CLI(sys.executable, command_prefix=[sys.executable, self.fixture])
        self.assertEqual(CLI(sys.executable)._command(["thread", "list"], {}), ([sys.executable, "thread", "list"], None))
        self.assertEqual(cli.send(Target(str(self.project), THREAD_ID), MESSAGE), "queued")
        for mode in ("invalid", "mismatch", "bad-delivery", "bad-run"):
            with self.subTest(mode=mode), patch.dict(os.environ, {"VOICE_TEST_RESULT": mode}):
                with self.assertRaises(UnknownDelivery):
                    cli.send(Target(str(self.project), THREAD_ID), MESSAGE)

    def test_send_without_project_uses_home_as_cwd(self):
        with patch.dict(os.environ, {"VOICE_TEST_PROJECT": str(Path.home())}):
            cli = CLI(command_prefix=[sys.executable, self.fixture])
            self.assertEqual(cli.send(Target(None, THREAD_ID), MESSAGE), "queued")
            self.assertEqual(CLI(self.launcher).send(Target(None, THREAD_ID), MESSAGE), "queued")

    def test_timeout_cancellation_and_prelaunch_errors(self):
        target = Target(str(self.project), THREAD_ID)
        cancelled = threading.Event()
        cli = CLI(self.launcher, cancelled)
        cancelled.set()
        with self.assertRaises(BeforeSend):
            cli.send(target, MESSAGE)
        with self.assertRaises(BeforeSend):
            CLI(self.project / "missing.cmd").send(target, MESSAGE)
        with self.assertRaises(BeforeSend):
            cli.send(Target(str(self.project), 'id" & x'), MESSAGE)
        # A real .cmd wrapper and its child must both release the project.
        with patch.dict(os.environ, {"VOICE_TEST_RESULT": "wait"}), self.assertRaises(UnknownDelivery):
            CLI(self.launcher, timeout=0.2).send(target, MESSAGE)
        fixture_command = [sys._base_executable, self.fixture]
        cli = CLI(timeout=0.12, command_prefix=fixture_command)
        with patch.dict(os.environ, {"VOICE_TEST_RESULT": "wait"}), self.assertRaises(UnknownDelivery):
            cli.send(target, MESSAGE)
        cancelled.clear()
        cli = CLI(cancel=cancelled, command_prefix=fixture_command)
        signal_cancel = threading.Timer(0.2, cancelled.set)
        signal_cancel.start()
        try:
            with patch.dict(os.environ, {"VOICE_TEST_RESULT": "wait"}), self.assertRaises(UnknownDelivery):
                cli.send(target, MESSAGE)
        finally:
            signal_cancel.cancel()

    def test_parse_flat_nested_and_latest_or_pinned(self):
        with patch.object(CLI, "_run", return_value=[
            {"threadId": "older", "updatedAt": "2025-05-12", "status": "idle"},
            {"thread": {"id": "newer", "title": "Newest", "activityAt": "2026-01-15"}, "status": "busy"},
        ]):
            threads = CLI().list(self.project)
        self.assertEqual(resolve(threads, "auto"), ThreadInfo("newer", "Newest", "2026-01-15", "busy"))
        self.assertEqual(resolve(threads, "older").id, "older")
        self.assertIsNone(resolve(threads, "missing"))
        self.assertIsNone(resolve([], "auto"))


class FollowTargetTests(unittest.TestCase):
    def test_same_tiptap_editor_in_main_and_nested_chat(self):
        edit = "tiptap ProseMirror composer-tiptap"
        chat = "relative flex min-h-0 min-w-0 flex-1 overflow-hidden bg-background"
        workspace = chat + " surface-grain"
        stack = "group/composer-stack relative"
        panel = "self-stretch bg-background shrink-0 border-l"
        self.assertEqual(_composer_kind(edit, [stack, chat, workspace]), "main")
        self.assertEqual(_composer_kind(edit, [stack, chat, panel, chat, workspace]), "side")
        for parents in ([stack, panel, chat, workspace], [chat, workspace], [stack, chat]):
            self.assertFalse(_composer_kind(edit, parents))
        self.assertFalse(_composer_kind("search", [stack, chat, workspace]))
        self.assertIsNone(resolve_foreground(SIDE, "local-env").target)
        self.assertEqual(resolve_foreground(SIDE, "remote").status, "unclaimed")

    def test_local_thread_draft_non_thread_and_remote_routes(self):
        local = parse_t3_url(WINDOW.url, "local-env")
        self.assertEqual(local.target, Target(None, DESKTOP.id))
        self.assertEqual(parse_t3_url("t3code://app/#/draft/draft-1", "local-env").status, "draft_paste")
        for fragment in ("settings", "settings/general", "linked/local-env/remote-env/thread-1",
                         "remote-env/desktop-thread", "local-env/bad%2Fid", ""):
            with self.subTest(fragment=fragment):
                result = parse_t3_url(f"t3code://app/#/{fragment}", "local-env")
                self.assertEqual(result.status, "unclaimed")
                self.assertIsNone(result.target)
        self.assertEqual(parse_t3_url(WINDOW.url, None).status, "unclaimed")

    def test_title_fallback_is_exact_unique_and_local(self):
        unavailable = replace(WINDOW, url="")
        local = replace(DESKTOP, environment_id="local-env")
        listing = [("Voice", [local]), ("Sample", [PROJECT_B])]
        self.assertEqual(resolve_foreground(unavailable, "local-env", listing).target, Target(None, DESKTOP.id))
        self.assertEqual(resolve_foreground(unavailable, None, listing).status, "unclaimed")
        self.assertEqual(resolve_foreground(replace(unavailable, window_title="Desktop thread"),
                                            "local-env", listing).via, "no_title_match")
        self.assertEqual(resolve_foreground(replace(unavailable, process_name="browser.exe"),
                                            "local-env", listing).via, "non_t3_window")
        collision = replace(local, id="duplicate", window_title=WINDOW.window_title)
        self.assertEqual(resolve_foreground(unavailable, "local-env", [*listing, ("Other", [collision])]).via,
                         "ambiguous_title")
        remote = replace(collision, environment_id="remote-env")
        self.assertEqual(resolve_foreground(unavailable, "local-env", [*listing, ("Other", [remote])]).via,
                         "nonlocal_environment")
        remote_window = replace(WINDOW, url="t3code://app/#/remote-env/desktop-thread")
        self.assertEqual(resolve_foreground(remote_window, "local-env", listing).via, "nonlocal_environment")


class MonitorTests(unittest.TestCase):
    def test_stale_results_refresh_coalescing_and_error(self):
        preferences = ["project-a", "cli-a"]
        entered = threading.Event()
        release = threading.Event()
        calls = []

        class FakeCLI:
            def __init__(self, launcher, cancel):
                self.launcher = launcher

            def list(self, project):
                calls.append((project, self.launcher))
                if project == "project-a":
                    entered.set()
                    release.wait(2)
                    return [DESKTOP]
                if self.launcher == "cli-b":
                    raise RuntimeError("CLI offline")
                return []

        monitor = T3ThreadMonitor(lambda: tuple(preferences), cli_factory=FakeCLI, interval=60)
        monitor.start()
        self.addCleanup(monitor.close)
        self.addCleanup(release.set)
        self.assertTrue(entered.wait(2))
        preferences[:] = ["project-b", "cli-b"]
        monitor.refresh(reset=True)
        for _ in range(15):
            monitor.refresh()
        release.set()
        wait_for(lambda: monitor.listing("project-b", "cli-b")[1] == "CLI offline")
        self.assertEqual(calls, [("project-a", "cli-a"), ("project-b", "cli-b")])
        self.assertEqual(monitor.listing("project-a", "cli-a"), ((), ""))
        preferences[1] = "cli-c"
        monitor.refresh(reset=True)
        wait_for(lambda: len(calls) == 3)
        self.assertEqual(monitor.listing("project-b", "cli-c"), ((), ""))
