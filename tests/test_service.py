"""Actual Qt process pipes with a synthetic sound device, SDK and in-memory channel."""
import os
os.environ["QT_QPA_PLATFORM"] = "offscreen"

import asyncio
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QProcess
from PySide6.QtWidgets import QApplication

from voice.environment import CHAT_KEY, DISCORD_KEY
from voice.service import Service


def simulate(home):
    import sounddevice as sd
    from voice import plugins
    from voice.engines import invoke
    from voice.runtime import serve

    assert not os.environ.get(CHAT_KEY) and not os.environ.get(DISCORD_KEY)

    def wait():
        deadline = time.monotonic() + 20
        while not (home / "release").exists() and time.monotonic() < deadline:
            time.sleep(0.01)

    class Input:
        def __init__(self, **kwargs):
            self.callback = kwargs["callback"]

        def start(self):
            if (home / "playing").exists():
                raise RuntimeError("microphone picked up playback")
            self.callback(bytes(1600), 800, None, None)

        def stop(self):
            pass

        def close(self):
            pass

    class Output:
        def __init__(self, **kwargs):
            pass

        def start(self):
            (home / "playing").touch()

        def abort(self):
            (home / "playing").unlink(missing_ok=True)

        close = abort

    class Engine:
        def start(self):
            if self.name == "stall-start":
                (home / "opening").touch()
                wait()

        async def stream_pcm(self, piece):
            yield bytes(16000)
            (home / "synthesis").touch()
            await invoke(wait)
            yield bytes(2400)

        def transcribe(self, wav):
            if self.name == "stall":
                (home / "decoding").touch()
                wait()
                return "stale"
            return "spoken"

        async def events(self):
            yield dict(type="ready")
            while True:
                if (home / "ping").exists():
                    (home / "ping").unlink()
                    yield dict(type="text", text="pong")
                await asyncio.sleep(0.01)

    def load(kind, name):
        engine = Engine()
        engine.name = name
        engine.voice_enabled = name == "fixture-voice"
        return engine

    sd.RawInputStream = Input
    sd.OutputStream = Output
    sd.InputStream = sd.RawOutputStream = None
    plugins.load = load
    asyncio.run(serve())


class WorkerIsolationTests(unittest.TestCase):
    def test_abandoned_check_cannot_keep_a_detached_worker_alive(self):
        for order in ("before", "after", "already_finished"):
            with self.subTest(order=order), patch("voice.service.QTimer.singleShot") as timer:
                worker = Service()
                first, replacement = Mock(), Mock()
                worker.process = first
                worker._buffers[first] = bytearray()
                worker._owners["blocked"] = first
                callback = Mock()
                key = worker.probe({}, callback)
                if order == "before":
                    worker.cancel_probe(key)
                    first.kill.assert_not_called()
                worker._stop("blocked")
                expire = timer.call_args.args[-1]
                if order == "already_finished":
                    worker._detach(first)
                    worker._terminal("blocked", dict(event="stopped"))
                else:
                    expire()
                worker.process = replacement
                if order != "before":
                    first.kill.assert_not_called()
                    worker.cancel_probe(key)
                if order == "already_finished":
                    timer.call_args.args[-1]()
                first.kill.assert_called_once()
                replacement.kill.assert_not_called()
                callback.assert_not_called()
                self.assertIs(worker.process, replacement)

    def test_cancelling_a_check_never_retires_the_current_worker_or_a_live_recording(self):
        with patch("voice.service.QTimer.singleShot") as timer:
            worker = Service()
            child = worker.process = Mock()
            worker._buffers[child] = bytearray()
            worker._owners["recording"] = child
            callback = Mock()
            key = worker.probe({}, callback)
            worker.cancel_probe(key)
            worker.cancel_probe(key)
            for queued in timer.call_args_list:
                queued.args[-1]()
            self.assertIs(worker.process, child)
            self.assertEqual(child.write.call_count, 2)
            worker._detach(child)
            worker._collect(child)
            child.kill.assert_not_called()
            worker._terminal(key, dict(event="done"))
            callback.assert_not_called()
            self.assertEqual(worker._owners, {"recording": child})
            self.assertFalse(worker._stopped | worker._stalled)

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.events = []
        self.worker = Service()
        self.worker.result.connect(self.events.append)
        self.worker.channel.connect(self.events.append)
        self.addCleanup(self.worker.close)
        self.addCleanup((self.root / "release").touch)
        self.enterContext(patch.dict(os.environ, {CHAT_KEY: "dummy1", DISCORD_KEY: "dummy2",
                                                  "PYTHONPATH": str(Path(__file__).resolve().parents[1])}))
        home = self.root

        class Substitute(QProcess):
            def start(self, program, args):
                assert args == ["-B", "-m", "voice.runtime"]
                super().start(program, ["-B", str(Path(__file__).resolve()), "--simulate", str(home)])

        self.enterContext(patch("voice.service.QProcess", Substitute))

    def wait(self, condition, timeout=7):
        deadline = time.monotonic() + timeout
        while not condition():
            self.app.processEvents()
            self.assertLess(time.monotonic(), deadline, self.events)
            time.sleep(0.005)

    def seen(self, key, event):
        return any(e["id"] == key and e["event"] == event for e in self.events)

    def connect(self):
        self.worker.connect_channel(channel={"name": "fixture"}, tts={}, agent={}, asr={})
        self.wait(lambda: any(e.get("text") == "渠道已连接 · 仅接收" for e in self.events))
        return self.worker.bridge

    def check_channel(self, key):
        (self.root / "ping").touch()
        self.wait(lambda: any(e.get("text") == "pong" and e["id"] == key for e in self.events))
        self.assertEqual(self.worker.bridge, key)
        self.assertFalse([e for e in self.events if e["event"] == "error"])

    def test_stalled_reader_stops_before_mic_and_keeps_finish_and_channel_responsive(self):
        channel = self.connect()
        read = self.worker.request("read", text="Hello.", tts={"name": "slow"})
        self.wait(lambda: (self.root / "playing").exists() and (self.root / "synthesis").exists())
        self.worker.stop()
        self.worker.dictate("dictation", asr={"name": "simple"})
        self.wait(lambda: self.seen("dictation", "recording"), 1)
        self.assertFalse((self.root / "playing").exists())
        self.worker.end_dictation("dictation")
        self.wait(lambda: self.seen("dictation", "done"), 1)
        self.wait(lambda: self.seen(read, "stopped"), 4)
        self.assertTrue(any(e.get("text") == "spoken" for e in self.events))
        self.check_channel(channel)
        (self.root / "release").touch()
        self.wait(lambda: read not in self.worker._owners)
        self.assertEqual([e["event"] for e in self.events if e["id"] == read].count("stopped"), 1)

    def test_cancelled_plugin_cannot_kill_replacement_capture_or_bridge(self):
        channel = self.connect()
        first = self.worker.process
        self.worker.dictate("old", asr={"name": "stall"})
        self.worker.end_dictation("old")
        self.wait((self.root / "decoding").exists)
        self.worker.end_dictation("old", cancel=True)
        unload = self.worker.request("unload", kind="asr")
        self.worker.dictate("new", asr={"name": "simple"})
        self.assertIsNot(self.worker.process, first)
        self.wait(lambda: self.seen("new", "recording") and self.seen("old", "stopped"))
        self.assertIs(self.worker._owners[channel], first)
        self.assertEqual(first.state(), QProcess.ProcessState.Running)
        self.worker.end_dictation("new")
        self.wait(lambda: self.seen("new", "done") and self.seen(unload, "done"))
        self.assertTrue(any(e.get("text") == "spoken" for e in self.events))
        self.check_channel(channel)
        self.worker.bridge_control("stop")
        self.wait(lambda: self.worker.bridge is None and first not in self.worker._buffers)
        self.assertIsNotNone(self.worker.process)
        self.assertFalse(any(e.get("text") == "stale" for e in self.events))

    def test_cancelled_last_owner_does_not_drop_new_worker_or_report_late_text(self):
        self.worker.dictate("old", asr={"name": "stall"})
        self.worker.end_dictation("old")
        self.wait((self.root / "decoding").exists)
        first = self.worker.process
        self.worker.end_dictation("old", cancel=True)
        self.worker.dictate("new", asr={"name": "simple"})
        self.wait(lambda: self.seen("new", "recording") and first not in self.worker._buffers)
        self.worker.end_dictation("new")
        self.wait(lambda: self.seen("new", "done"))
        self.assertFalse(self.seen("old", "transcript"))
        self.assertTrue(self.seen("old", "stopped"))
        self.assertFalse(self.worker._owners)
        self.assertFalse(self.worker._stopped)
        self.assertEqual(len(self.worker._buffers), 1)

    def test_disconnected_probe_releases_real_stalled_process_while_new_mic_is_open(self):
        spec = {"name": "slow"}
        load = self.worker.request("load", kind="tts", tts=spec)
        self.wait(lambda: self.seen(load, "done"))
        callback = Mock()
        check = self.worker.probe(dict(kind="tts", spec=spec), callback)
        self.wait((self.root / "synthesis").exists)
        self.worker.dictate("old", asr={"name": "stall"})
        self.worker.end_dictation("old")
        self.wait((self.root / "decoding").exists)
        first = self.worker.process
        self.worker.end_dictation("old", cancel=True)
        self.wait(lambda: self.seen("old", "stopped"))
        self.assertIn(first, self.worker._buffers)
        self.worker.dictate("new", asr={"name": "simple"})
        self.wait(lambda: self.seen("new", "recording"))
        self.worker.cancel_probe(check)
        self.wait(lambda: first not in self.worker._buffers)
        self.worker.end_dictation("new")
        self.wait(lambda: self.seen("new", "done"))
        self.assertFalse(self.worker._owners)
        self.assertFalse(self.worker._probes)
        self.assertFalse(self.worker._stopped | self.worker._stalled)
        callback.assert_not_called()

    def verify_immediate_dictation(self, key, stop):
        self.wait((self.root / "opening").exists)
        first = self.worker.process
        stop()
        self.worker.dictate("next", asr={"name": "simple"})
        self.assertIsNot(self.worker.process, first)
        self.worker.end_dictation("next")
        self.wait(lambda: self.seen("next", "done") and self.seen(key, "stopped"))
        self.assertTrue(any(e["id"] == "next" and e.get("text") == "spoken" for e in self.events))
        self.assertFalse([e for e in self.events if e["event"] == "error"])
        self.wait(lambda: first not in self.worker._buffers)

    def test_cancel_stalled_live_asr_and_immediately_dictate(self):
        key = self.worker.request("live", asr={"name": "stall-start"}, tts={}, agent={"name": ""})
        self.verify_immediate_dictation(key, self.worker.stop)

    def test_cancel_channel_during_switch_from_builtin_to_stalled_plugin(self):
        self.worker.connect_channel(channel={"name": "fixture-voice"}, agent={"name": ""}, tts={},
                                    asr={"name": "qwen3_asr"},
                                    asr_choices={"stall-start": {"name": "stall-start"}})
        key = self.worker.bridge
        self.wait(lambda: self.seen(key, "controls"))
        scope = next(e["scope"] for e in self.events if e["event"] == "controls")
        self.worker.bridge_control("adjust", field="asr_engine", value="stall-start", scope=scope)
        self.verify_immediate_dictation(key, lambda: self.worker.bridge_control("stop"))

    def test_cancelled_preload_never_overwrites_new_status_or_disconnects_channel(self):
        channel = self.connect()
        prepared = []
        self.worker.prepared.connect(prepared.append)
        for kind in ("tts", "asr"):
            self.worker.preload(kind, {"name": "stall-start"})
            self.wait((self.root / "opening").exists)
            (self.root / "opening").unlink()
            self.worker.preload(kind, {"name": "simple"})
            self.wait(lambda: any(e["kind"] == kind for e in prepared))
        (self.root / "release").touch()
        self.wait(lambda: not self.worker._preloads)
        self.assertEqual([(e["kind"], e["event"]) for e in prepared], [("tts", "done"), ("asr", "done")])
        self.assertIsNone(self.worker.active)
        self.check_channel(channel)

    def test_replacing_worker_retires_the_other_background_load(self):
        active = self.connect()
        prepared, retired = [], []
        self.worker.prepared.connect(prepared.append)
        self.worker.invalidated.connect(lambda: retired.append(True))
        self.worker.preload("asr", {"name": "stall-start"})
        self.wait((self.root / "opening").exists)
        (self.root / "opening").unlink()
        self.worker.preload("tts", {"name": "stall-start"})
        self.wait((self.root / "opening").exists)
        child = self.worker.process
        self.worker.preload("tts", {"name": "simple"})
        self.assertIsNot(self.worker.process, child)
        self.assertEqual(retired, [True])
        self.wait(lambda: len(prepared) == 1)
        (self.root / "release").touch()
        self.wait(lambda: not self.worker._preloads)
        self.assertEqual([(e["kind"], e["event"]) for e in prepared], [("tts", "done")])
        self.check_channel(active)

    def test_synchronous_failed_to_start_releases_all_three_roles_immediately(self):
        class CannotStart(QProcess):
            def start(self, program, args):
                self.errorOccurred.emit(QProcess.ProcessError.FailedToStart)

        with patch("voice.service.QProcess", CannotStart):
            self.worker.dictate("failed", asr={"name": "fixture"})
            job = self.worker.request("load", kind="tts", tts={"name": "windows"})
            self.worker.connect_channel(channel={"name": "fixture"})
            self.worker.prepared.connect(self.events.append)
            self.worker.preload("asr", {"name": "simple"})
        self.assertTrue(self.seen(job + 2, "error"))
        self.assertFalse(self.worker._preloads)
        self.assertTrue(self.seen("failed", "error"))
        self.assertTrue(self.seen(job, "error"))
        self.assertTrue(self.seen(job + 1, "error"))
        self.assertIsNone(self.worker.process)
        self.assertIsNone(self.worker.active)
        self.assertIsNone(self.worker.bridge)
        self.assertFalse(self.worker.dictations)
        self.assertFalse(self.worker._owners)
        self.assertFalse(self.worker._buffers)
        self.assertFalse(self.worker._plugin_inputs)
        self.worker.dictate("retry", asr={"name": "simple"})
        self.worker.end_dictation("retry")
        self.wait(lambda: self.seen("retry", "done"))

    def test_cancel_slow_file_asr_and_immediately_dictate_again(self):
        from voice.audio import wav_bytes

        audio = self.root / "example.wav"
        audio.write_bytes(wav_bytes(bytes(8000)))
        file_job = self.worker.request("transcribe", path=str(audio), asr={"name": "stall"})
        self.wait((self.root / "decoding").exists)
        first = self.worker.process
        self.worker.stop()
        self.worker.dictate("rapid", asr={"name": "simple"})
        self.assertIsNot(self.worker.process, first)
        self.worker.end_dictation("rapid")
        self.wait(lambda: self.seen("rapid", "done") and self.seen(file_job, "stopped"))
        self.assertTrue(any(e.get("text") == "spoken" for e in self.events))
        self.assertFalse(self.seen(file_job, "transcript"))

    def test_failed_detached_launch_reports_failure_on_both_qt_signatures(self):
        from voice.desktop import VoicePanel
        for result in (False, (False, 0)):
            with self.subTest(result=result), patch("voice.desktop.QProcess") as factory:
                panel = Mock()
                factory.return_value.startDetached.return_value = result
                VoicePanel._manage_plugins(panel, self.root / "Plugins.exe")
                panel._notify.assert_called_once()

    def test_manager_does_not_inherit_voice_keys(self):
        from voice.desktop import VoicePanel
        manager = self.root / "Plugins.exe"
        with patch("voice.desktop.QProcess") as factory:
            factory.return_value.startDetached.return_value = True
            VoicePanel._manage_plugins(Mock(), manager)
        child = factory.return_value
        env = child.setProcessEnvironment.call_args.args[0]
        self.assertFalse(env.contains(CHAT_KEY))
        self.assertFalse(env.contains(DISCORD_KEY))
        child.setProgram.assert_called_once_with(str(manager))
        child.startDetached.assert_called_once_with()


if __name__ == "__main__" and sys.argv[1:2] == ["--simulate"]:
    simulate(Path(sys.argv[2]))


class CommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_exit_during_stop_allows_both_roles_to_finish_cleanup_once(self):
        from voice.runtime import Commands, Runtime

        runtime = Runtime(Mock())
        commands = Commands(runtime)
        runtime.bridge_id = commands.bridge_id = 1
        runtime.current = 2
        retiring = [asyncio.Event(), asyncio.Event()]
        started = [asyncio.Event(), asyncio.Event()]
        release = asyncio.Event()
        closed = []

        async def role(index):
            try:
                started[index].set()
                await asyncio.Future()
            finally:
                retiring[index].set()
                await release.wait()
                closed.append(index)

        channel = runtime.channel_task = asyncio.create_task(role(0))
        desktop = runtime.task = asyncio.create_task(role(1))
        async with asyncio.timeout(3):
            await asyncio.gather(*(event.wait() for event in started))
            for key in (1, 2):
                commands.submit(dict(action="stop", id=key))
            await asyncio.gather(*(event.wait() for event in retiring))
            shutdown = asyncio.create_task(commands.close())
            # Give the cancelled queue consumers time to unwind before cleanup can finish.
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            release.set()
            await shutdown
        self.assertCountEqual(closed, [0, 1])
        self.assertEqual([t.cancelling() for t in (channel, desktop)], [1, 1])
        self.assertIsNone(runtime.task)
        self.assertIsNone(runtime.channel_task)

    async def test_channel_stop_and_mute_do_not_block_recording_or_other_commands(self):
        from voice.runtime import Commands

        for action in ("stop", "mute"):
            entered = asyncio.Event()
            release = asyncio.Event()
            calls = []
            arrival = asyncio.Event()

            async def receive(item, *, access):
                if item["id"] == 1 and item["action"] == action:
                    entered.set()
                    await release.wait()
                calls.append((item["id"], item["action"]))
                if ("mic", "finish") in calls and (2, "stop") in calls:
                    arrival.set()

            host = Mock(receive=receive)
            commands = Commands(host)
            try:
                commands.submit(dict(id=1, action="connect"))
                commands.submit(dict(id=1, action=action))
                await asyncio.wait_for(entered.wait(), 1)
                for key, verb in ((2, "load"), ("mic", "dictate"), ("mic", "finish"), (2, "stop")):
                    commands.submit(dict(id=key, action=verb))
                await asyncio.wait_for(arrival.wait(), 1)
                self.assertLess(calls.index(("mic", "dictate")), calls.index(("mic", "finish")))
                self.assertLess(calls.index((2, "load")), calls.index((2, "stop")))
                self.assertNotIn((1, action), calls)
                release.set()
                await asyncio.wait_for(commands.channel.join(), 1)
                self.assertEqual(calls[-1], (1, action))
            finally:
                from unittest.mock import AsyncMock
                host.close = AsyncMock()
                await commands.close()

    async def test_post_arriving_after_disconnect_cannot_replace_foreground_job(self):
        from voice.runtime import Commands, Runtime

        events = []
        runtime = Runtime(events.append)
        commands = Commands(runtime)
        self.addAsyncCleanup(commands.close)
        started = asyncio.Event()
        release = asyncio.Event()

        async def execute(request, **kwargs):
            started.set()
            await release.wait()
            return "desktop"

        with patch.object(runtime, "execute", side_effect=execute):
            commands.submit(dict(id=2, action="chat"))
            await asyncio.wait_for(started.wait(), 1)
            desktop = runtime.task
            commands.bridge_id = 1
            self.assertIsNone(runtime.bridge_id)
            for command in (dict(action="post", text="late", post_id="abc"),
                            dict(action="levels", volume=20), dict(action="stop"),
                            dict(action="adjust", field="model", value="another")):
                commands.submit(dict(id=1, **command))
            await asyncio.wait_for(commands.channel.join(), 1)
            self.assertIs(runtime.task, desktop)
            self.assertEqual(runtime.current, 2)
            self.assertEqual(runtime.volume, 1.0)
            self.assertFalse(desktop.done())
            release.set()
            await asyncio.wait_for(desktop, 1)
            self.assertEqual(events, [dict(id=2, event="done", text="desktop")])
