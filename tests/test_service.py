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
    # The two workers can close simultaneously. Windows text append is not
    # atomic across handles, so each process writes its own evidence.
    voices = home / f"voices-{os.getpid()}"
    decoders = home / f"decoders-{os.getpid()}"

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
        @property
        def startup_stage(self):
            return "预热语言模型" if self.name == "progress-start" else ""

        def start(self):
            if self.kind == "asr":
                if self.name == "failed-open":
                    raise RuntimeError("open failed")
                with decoders.open("a") as log:
                    print("open", self.name, os.getpid(), file=log)
            if self.kind == "tts":
                with voices.open("a") as log:
                    print("open", self.name, os.getpid(), file=log)
            if self.name in ("stall-start", "progress-start"):
                (home / "opening").touch()
                wait()

        def close(self):
            if self.kind == "asr":
                with decoders.open("a") as log:
                    print("close", self.name, os.getpid(), file=log)
                if self.name == "bad-close":
                    raise RuntimeError("close failed")
            if self.kind == "tts":
                with voices.open("a") as log:
                    print("close", self.name, os.getpid(), file=log)
                if self.name == "bad-close":
                    raise RuntimeError("close failed")

        async def send_event(self, event):
            pass

        def reply(self, text):
            return text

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
        engine.kind = kind
        engine.name = name
        engine.voice_enabled = name == "fixture-voice"
        return engine

    sd.RawInputStream = Input
    sd.OutputStream = Output
    sd.InputStream = sd.RawOutputStream = None
    plugins.load = load
    asyncio.run(serve())


class WorkerIsolationTests(unittest.TestCase):
    def test_cleanup_must_be_acknowledged_before_load_and_cannot_cross_channels(self):
        for outcome in ("stopped", "lost", "missing_ack", "replaced"):
            with self.subTest(outcome=outcome):
                worker = Service()
                first, second = Mock(), Mock()
                worker.process = second
                worker._buffers[second] = bytearray()
                worker._tts_workers.add(second)
                worker.bridge = 42
                worker._owners[42] = first
                events = []
                worker.result.connect(events.append)
                key = worker.request("load", kind="tts", manual_tts=True, channel_id=42, tts={"name": "sample"})
                other, = worker._model_switch.pending
                first.write.assert_not_called()
                if outcome == "stopped":
                    worker.stop()
                    worker._terminal(other, dict(id=other, event="stopped"))
                elif outcome == "lost":
                    second.readAllStandardOutput.return_value = b""
                    worker._lost(second)
                elif outcome == "missing_ack":
                    worker._terminal(other, dict(id=other, event="done"))
                else:
                    worker.bridge = 43
                    worker._owners[43] = second
                    worker._terminal(other, dict(id=other, event="done", tts_released=True))
                first.write.assert_not_called()
                self.assertEqual([(e["id"], e["event"]) for e in events],
                                 [(key, "stopped" if outcome == "stopped" else "error")])
                # No request reached the channel, so its previous voice could
                # still be playing. A failed load must not report it unloaded.
                self.assertNotIn("tts_unloaded", events[0])
                self.assertNotIn("tts_unconfirmed", events[0])
                self.assertNotIn(key, worker._owners)
                self.assertNotIn(other, worker._owners)
                self.assertIsNone(worker.active)

    def test_late_stop_does_not_mask_committed_unload_waiting_on_desktop(self):
        worker = Service()
        first, second = Mock(), Mock()
        worker.process = second
        worker._tts_workers.add(second)
        worker.bridge = 42
        worker._owners[42] = first
        events = []
        worker.result.connect(events.append)
        key = worker.request("unload", kind="tts", manual_tts=True, channel_id=42)
        other, = worker._model_switch.pending
        worker.stop()
        worker._terminal(key, dict(id=key, event="done", tts_unloaded=True))
        worker._terminal(key, dict(id=key, event="stopped"))
        self.assertFalse(events)
        worker._terminal(other, dict(id=other, event="done", tts_released=True))
        self.assertEqual(events, [dict(id=key, event="done", tts_unloaded=True)])
        self.assertEqual(worker._owners, {42: first})

    def test_primary_asr_refusal_still_collects_the_other_workers_release(self):
        worker = Service()
        channel, other = Mock(), Mock()
        worker.bridge = 42
        worker._owners[42] = channel
        worker.process = other
        worker._asr_workers.update((channel, other))
        events = []
        worker.result.connect(events.append)
        key = worker.request("unload", kind="asr", manual_asr=True, channel_id=42)
        cleanup, = worker._model_switch.pending
        worker._terminal(key, dict(id=key, event="error", text="频道正在收音", asr_unloaded=False))
        self.assertFalse(events)
        self.assertEqual(worker.active, key)
        worker._terminal(cleanup, dict(id=cleanup, event="done", asr_released=True))
        self.assertEqual(events, [dict(id=key, event="error", text="频道正在收音", asr_unloaded=False)])
        self.assertEqual(worker._asr_workers, {channel})
        self.assertEqual(worker._owners, {42: channel})

    def test_secondary_load_cleanup_failure_does_not_commit_the_asr_selection(self):
        worker = Service()
        channel, other = Mock(), Mock()
        worker.bridge = 42
        worker._owners[42] = channel
        worker.process = other
        worker._asr_workers.add(other)
        events = []
        worker.result.connect(events.append)
        worker.request("load", kind="asr", manual_asr=True, channel_id=42, asr=dict(name="small"))
        cleanup, = worker._model_switch.pending
        worker._terminal(cleanup, dict(id=cleanup, event="error", text="release failed"))
        channel.write.assert_not_called()
        self.assertTrue(events[0]["asr_unchanged"])
        self.assertNotIn("asr_unloaded", events[0])

    def test_cancel_start_to_unload_gives_channel_time_to_join_blocking_sdk(self):
        worker = Service()
        child = worker.process = Mock()
        worker.bridge = 42
        worker._owners[42] = child
        key = worker.request("load", kind="asr", manual_asr=True, channel_id=42, asr=dict(name="slow"))
        with patch("voice.service.QTimer.singleShot") as timer:
            worker.stop(unloading_next=True)
            timer.call_args.args[-1]()
            self.assertIs(worker.process, child)
            self.assertEqual(worker.active, key)
            self.assertEqual(timer.call_count, 2)
            worker._terminal(key, dict(id=key, event="stopped"))
            timer.call_args.args[-1]()
            self.assertIs(worker.process, child)
            self.assertIsNone(worker.active)

    def test_esc_during_slow_tts_release_does_not_detach_live_channel(self):
        worker = Service()
        child = worker.process = Mock()
        worker.bridge = 42
        worker._owners[42] = child
        events = []
        worker.result.connect(events.append)
        key = worker.request("unload", kind="tts", manual_tts=True, channel_id=42)
        with patch("voice.service.QTimer.singleShot") as timer:
            worker.stop()
            timer.call_args.args[-1]()
            self.assertEqual(timer.call_count, 2)
        self.assertIs(worker.process, child)
        self.assertEqual(worker.active, key)
        self.assertEqual(events[-1]["event"], "notice")
        worker._terminal(key, dict(id=key, event="done", tts_unloaded=True))
        timer.call_args.args[-1]()
        self.assertIs(worker.process, child)
        self.assertEqual(events[-1]["event"], "done")
        self.assertIsNone(worker.active)

    def test_late_stop_preserves_completed_tts_switch(self):
        worker = Service()
        events = []
        worker.result.connect(events.append)
        worker.active = 42
        worker._stopped.add(42)
        response = dict(id=42, event="done", tts_unloaded=True, text="已卸载")
        worker._terminal(42, response)
        self.assertEqual(events, [response])

    def test_esc_cannot_mask_failed_managed_tts_cleanup(self):
        worker = Service()
        events = []
        worker.result.connect(events.append)
        worker.active = 42
        worker._stopped.add(42)
        response = dict(id=42, event="error", tts_unloaded=True, tts_unconfirmed=True, text="卸载未确认")
        worker._terminal(42, response)
        self.assertEqual(events, [response])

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

    def voice_channel(self):
        self.worker.connect_channel(channel={"name": "fixture-voice"}, agent={"name": "echo"},
                                    tts={"name": "original"}, asr={})
        key = self.worker.bridge
        self.wait(lambda: self.seen(key, "ready_channel"))
        return key

    def test_idle_exit_dry_run_releases_the_same_worker_and_preserves_input(self):
        key = self.connect()
        results = []

        def confirm(blockers):
            results.append(blockers)
            self.worker.finish_idle_exit(False)

        self.wait(lambda: self.worker.lifecycle_state()["channel_state"] == "idle")
        self.worker.request_idle_exit(confirm)
        self.wait(lambda: results)
        self.assertEqual(results, [[]])
        self.check_channel(key)
        self.assertFalse(any(e["event"] in ("idle_result", "lifecycle") for e in self.events))
        self.worker.request_idle_exit(confirm)
        self.worker.bridge_control("levels", volume=50)
        self.assertTrue(results[-1])
        self.worker.request_idle_exit(confirm)
        self.wait(lambda: len(results) == 3)
        self.assertEqual(results[-1], [])
        self.assertEqual(key, self.worker.bridge)

    def test_idle_exit_waits_for_real_worker_exit(self):
        self.connect()
        self.wait(lambda: self.worker.lifecycle_state()["channel_state"] == "idle")
        finished, results = [], []
        self.worker.process.finished.connect(lambda code, how: finished.append((code, how)))

        def confirm(blockers):
            results.append(blockers)
            self.worker.finish_idle_exit(not blockers)
            if not blockers:
                self.worker.when_idle_exited(lambda: results.append("exited"))

        self.worker.request_idle_exit(confirm)
        self.wait(lambda: len(results) == 2)
        self.assertEqual(results, [[], "exited"])
        self.assertEqual(finished, [(0, QProcess.ExitStatus.NormalExit)])
        self.assertFalse(self.worker._buffers)

    def test_asr_only_channel_never_reports_empty_speech_spec_as_warming(self):
        self.worker.connect_channel(channel={"name": "fixture-voice"}, agent={"name": "echo"},
                                    tts={"name": "", "options": {}}, asr={"name": "original"})
        key = self.worker.bridge
        self.assertFalse(self.worker.warming_tts or self.worker.has_tts)
        self.wait(lambda: self.seen(key, "ready_channel"))
        self.assertFalse(self.worker.warming_tts or self.worker.has_tts)
        self.assertFalse(self.voice_log())
        load = self.switch(key, "added")
        self.wait(lambda: self.seen(load, "done"))
        self.assertTrue(self.worker.has_tts)
        unload = self.switch(key)
        self.wait(lambda: self.seen(unload, "done"))
        self.assertFalse(self.worker.has_tts)
        self.check_channel(key)

    def switch(self, channel, voice=None):
        params = dict(tts={"name": voice}) if voice else {}
        return self.worker.request("load" if voice else "unload", kind="tts", manual_tts=True,
                                   channel_id=channel, **params)

    def voice_log(self):
        return [line for log in self.root.glob("voices-*") for line in log.read_text().splitlines()]

    def decoder_log(self):
        return [line for log in self.root.glob("decoders-*") for line in log.read_text().splitlines()]

    def switch_asr(self, name=None):
        params = dict(asr={"name": name}) if name else {}
        key = self.worker.request("load" if name else "unload", kind="asr", manual_asr=True,
                                  channel_id=self.worker.bridge, **params)
        self.wait(lambda: self.worker.active is None)
        return next(e for e in self.events if e["id"] == key and e["event"] in ("error", "done"))

    def test_manual_asr_switch_releases_detached_copy_and_reuses_channel_decoder_for_dictation(self):
        self.worker.preload("asr", {"name": "large"})
        self.worker.connect_channel(channel={"name": "fixture-voice"}, agent={"name": "echo"},
                                    tts={}, asr={"name": "large"})
        channel = self.worker.bridge
        self.wait(lambda: self.seen(channel, "ready_channel") and not self.worker._preloads)
        self.assertEqual(len(self.decoder_log()), 1)
        first = self.worker.process
        self.worker._detach(first)
        other = self.worker.request("load", kind="asr", asr={"name": "extra"})
        self.wait(lambda: self.seen(other, "done"))
        self.assertIsNot(first, self.worker.process)
        self.assertEqual(self.switch_asr("small")["event"], "done")
        self.assertIn("close extra", " ".join(self.decoder_log()))
        self.assertIn("close large", " ".join(self.decoder_log()))
        self.worker.dictate("next", asr={"name": "small"})
        self.assertIs(self.worker._owners["next"], first)
        self.worker.end_dictation("next")
        self.wait(lambda: self.seen("next", "done"))
        self.assertTrue(self.switch_asr()["asr_unloaded"])
        self.assertFalse(self.worker._asr_workers)
        self.assertEqual([s.split()[0] for s in self.decoder_log() if "small" in s], ["open", "close"])
        self.check_channel(channel)

    def test_auto_attached_decoder_is_reused_after_detach_without_a_manual_load(self):
        spec = dict(name="large", options=dict(private="model-setting"))
        self.worker.connect_channel(channel={"name": "fixture-voice"}, agent={"name": "echo"},
                                    tts={}, asr=spec)
        channel = self.worker.bridge
        self.wait(lambda: self.seen(channel, "ready_channel"))
        owner = self.worker.process
        self.worker._detach(owner)
        self.worker.dictate("after", asr=spec)
        self.assertIs(self.worker._owners["after"], owner)
        self.worker.end_dictation("after")
        self.wait(lambda: self.seen("after", "done"))
        self.assertEqual(len(self.decoder_log()), 1)
        self.assertNotIn("model-setting", repr(self.events))
        self.assertNotIn("_desktop_asr", repr(self.events))
        self.assertTrue(self.switch_asr()["asr_unloaded"])
        self.check_channel(channel)

    def test_failed_asr_open_does_not_make_the_picker_start_a_cold_model(self):
        self.worker.preload("asr", {"name": "failed-open"})
        self.wait(lambda: not self.worker._preloads)
        self.assertFalse(self.worker.has_asr)
        self.assertEqual(self.switch_asr("failed-open")["event"], "error")
        self.assertFalse(self.worker.has_asr)
        self.assertEqual(self.switch_asr("small")["event"], "done")
        self.assertTrue(self.worker.has_asr)

    def test_asr_cleanup_failure_on_other_worker_never_acknowledges_release(self):
        channel = self.voice_channel()
        self.worker._detach(self.worker.process)
        job = self.worker.request("load", kind="asr", asr={"name": "bad-close"})
        self.wait(lambda: self.seen(job, "done"))
        failed = self.switch_asr()
        self.assertEqual(failed["event"], "error")
        self.assertTrue(failed["asr_unconfirmed"])
        self.assertEqual(self.switch_asr("small")["event"], "done")
        self.assertEqual(channel, self.worker.bridge)
        self.assertFalse(any(s.startswith("close original ") for s in self.voice_log()))

    def test_read_after_asr_detach_reuses_voice_loaded_before_connect(self):
        spec = dict(name="exclusive", options=dict(path="private-model", reference="private-script"))
        load = self.worker.request("load", kind="tts", manual_tts=True, channel_id=None, tts=spec)
        self.wait(lambda: self.seen(load, "done"))
        first = self.worker.process
        self.worker.connect_channel(channel={"name": "fixture-voice"}, agent={"name": "echo"}, tts=spec, asr={})
        channel = self.worker.bridge
        self.wait(lambda: self.seen(channel, "ready_channel"))
        self.worker.dictate("old", asr={"name": "stall"})
        self.worker.end_dictation("old")
        self.wait((self.root / "decoding").exists)
        self.worker.end_dictation("old", cancel=True)
        read = self.worker.request("read", text="hello", tts=spec)
        self.wait((self.root / "synthesis").exists)
        self.assertIsNot(self.worker.process, first)
        self.assertIs(self.worker._owners[read], first)
        self.assertEqual(sum(s.startswith("open exclusive ") for s in self.voice_log()), 1)
        self.assertNotIn("private-", repr(self.events))
        self.worker.stop()
        (self.root / "release").touch()
        self.wait(lambda: self.seen(read, "stopped"))
        self.check_channel(channel)

    def test_only_attached_channel_voice_is_reused_after_unmute(self):
        spec = dict(name="sample", options=dict(voice="one"))
        self.worker.connect_channel(channel={"name": "fixture-voice"}, agent={"name": "echo"},
                                    tts=spec, asr={}, muted=True)
        channel = self.worker.bridge
        self.wait(lambda: self.seen(channel, "ready_channel"))
        self.assertIsNone(self.worker._channel_voice)
        self.assertFalse(self.voice_log())
        first = self.worker.process
        self.worker._detach(first)
        self.worker.bridge_control("mute", muted=False)
        self.wait(lambda: any(e.get("tts") is True for e in self.events))
        self.assertEqual(self.worker._channel_voice, spec)
        spec["options"]["voice"] = "two"
        read = self.worker.request("read", text="hello", tts=spec)
        self.assertIsNot(self.worker._owners[read], first)
        self.worker.stop()
        self.wait(lambda: self.seen(read, "stopped"))
        job = self.switch(channel)
        self.wait(lambda: self.seen(job, "done"))
        self.assertIsNone(self.worker._channel_voice)

    def test_manual_unload_waits_for_cancelled_preload_worker_exit(self):
        self.worker.preload("tts", {"name": "stall-start"})
        self.wait((self.root / "opening").exists)
        first = self.worker.process
        # Hold the cancellation deadline until the replacement worker has
        # replied. Its process startup time can exceed the real 1.8 s timeout.
        with patch("voice.service.QTimer.singleShot") as timer:
            self.worker.cancel_preload("tts")
            expire = timer.call_args.args[-1]
        cleanup = self.worker.request("unload", kind="tts")
        self.wait(lambda: self.seen(cleanup, "done"))
        self.assertIn(first, self.worker._buffers)
        at_done = []
        self.worker.result.connect(lambda e: at_done.append(first in self.worker._buffers)
                                   if e["event"] == "done" else None)
        job = self.switch(None)
        self.wait(lambda: self.worker._model_switch is None or self.worker._model_switch.result is not None)
        self.assertFalse(self.seen(job, "done"))
        self.assertIn(first, self.worker._model_switch.exiting)
        expire()
        self.wait(lambda: self.seen(job, "done"), 5)
        self.assertEqual(at_done, [False])
        self.assertIsNone(self.worker.active)

    def test_failed_secondary_cleanup_waits_for_exit_before_explicit_reload(self):
        channel = self.voice_channel()
        first = self.worker.process
        self.worker._detach(first)
        job = self.worker.request("load", kind="tts", tts={"name": "bad-close"})
        self.wait(lambda: self.seen(job, "done"))
        other = self.worker.process
        job = self.switch(channel, "restored")
        self.wait(lambda: self.seen(job, "error"))
        self.assertFalse(any("restored" in line for line in self.voice_log()))
        job = self.switch(channel, "restored")
        self.wait(lambda: self.seen(job, "done"))
        self.assertNotIn(other, self.worker._buffers)
        self.assertIs(self.worker._owners[channel], first)
        self.assertEqual(sum(s.startswith("open restored ") for s in self.voice_log()), 1)

    def test_unload_after_a_failed_switch_confirms_secondary_exit_and_keeps_the_channel(self):
        channel = self.voice_channel()
        primary = self.worker._owners[channel]
        self.worker.dictate("old", asr={"name": "stall"})
        self.worker.end_dictation("old")
        self.wait((self.root / "decoding").exists)
        self.worker.end_dictation("old", cancel=True)
        load = self.worker.request("load", kind="tts", tts={"name": "bad-close"})
        self.wait(lambda: self.seen(load, "done"))
        secondary = self.worker.process
        self.assertIsNot(secondary, primary)
        change = self.switch(channel, "bad-close")
        self.wait(lambda: self.seen(change, "error"))
        self.assertFalse(self.seen(change, "done"))
        at_done = []
        self.worker.result.connect(lambda e: at_done.append(secondary in self.worker._buffers)
                                   if e["event"] == "done" else None)
        unload = self.switch(channel)
        self.wait(lambda: self.seen(unload, "done"))
        self.assertEqual(at_done, [False])
        self.assertEqual(sum(s.startswith("close bad-close ") for s in self.voice_log()), 1)
        self.assertIsNone(self.worker.active)
        self.assertIs(self.worker._owners[channel], primary)
        (self.root / "release").touch()
        self.wait(lambda: "old" not in self.worker._owners)
        restart = self.switch(channel, "restored")
        self.wait(lambda: self.seen(restart, "done"))
        self.assertIs(self.worker._owners[channel], primary)
        self.assertFalse(self.seen(restart, "error"))
        self.assertIsNone(self.worker._model_switch)

    def verify_voice_recovery(self, channel, first):
        key = self.switch(channel)
        self.wait(lambda: self.seen(key, "done"))
        self.assertTrue(next(e for e in self.events if e["id"] == key)["tts_unloaded"])
        for _ in range(2):
            key = self.switch(channel, "restored")
            self.wait(lambda: self.seen(key, "done"))
        self.assertIs(self.worker._owners[channel], first)
        controls = [e["tts"] for e in self.events if e["event"] == "controls" and e["id"] == channel]
        self.assertEqual(controls, [True, False, True])
        lines = self.voice_log()
        # Windows venv launchers can have a different PID from the actual interpreter.
        pid = next(s.split()[-1] for s in lines if s.startswith("open original "))
        self.assertEqual([s for s in lines if "restored" in s], [f"open restored {pid}"])
        self.assertIn(f"close original {pid}", lines)
        self.check_channel(channel)

    def test_cancel_slow_manual_load_then_switch_on_original_channel(self):
        channel = self.voice_channel()
        first = self.worker.process
        job = self.switch(channel, "stall-start")
        self.wait((self.root / "opening").exists)
        self.worker.stop()
        self.wait(lambda: self.seen(job, "stopped"), 4)
        self.assertIsNone(self.worker.process)
        self.worker.dictate("next", asr={"name": "simple"})
        self.worker.end_dictation("next")
        self.wait(lambda: self.seen("next", "done"))
        replacement = self.worker.process
        (self.root / "release").touch()
        self.wait(lambda: job not in self.worker._owners)
        self.verify_voice_recovery(channel, first)
        self.assertIs(self.worker.process, replacement)
        read = self.worker.request("read", tts={"name": "restored"}, text="hello")
        self.assertIs(self.worker._owners[read], first)
        self.wait((self.root / "synthesis").exists)
        self.worker.stop()
        self.wait(lambda: self.worker.active is None)
        self.assertEqual(sum(s.startswith("open restored ") for s in self.voice_log()), 1)

    def test_cancel_plugin_preload_then_internal_unload_and_manual_switch(self):
        channel = self.voice_channel()
        first = self.worker.process
        self.worker.preload("tts", {"name": "stall-start"})
        self.wait((self.root / "opening").exists)
        self.worker.cancel_preload("tts")
        cleanup = self.worker.request("unload", kind="tts")
        self.assertIsNot(self.worker.process, first)
        self.wait(lambda: self.seen(cleanup, "done"))
        self.assertIn("频道保持原状", next(e["text"] for e in self.events if e["id"] == cleanup))
        (self.root / "release").touch()
        self.wait(lambda: not self.worker._preloads)
        self.verify_voice_recovery(channel, first)

    def test_asr_detach_releases_both_desktop_and_channel_before_reporting_success(self):
        channel = self.voice_channel()
        first = self.worker.process
        self.worker.dictate("old", asr={"name": "stall"})
        self.worker.end_dictation("old")
        self.wait((self.root / "decoding").exists)
        self.worker.end_dictation("old", cancel=True)
        job = self.worker.request("load", kind="tts", tts={"name": "other"})
        self.wait(lambda: self.seen(job, "done"))
        other = self.worker.process
        self.assertIsNot(first, other)
        self.verify_voice_recovery(channel, first)
        self.assertEqual(sum(s.startswith("close other ") for s in self.voice_log()), 1)

    def test_secondary_release_error_cannot_be_overwritten_by_channel_success(self):
        channel = self.voice_channel()
        self.worker._detach(self.worker.process)
        job = self.worker.request("load", kind="tts", tts={"name": "bad-close"})
        self.wait(lambda: self.seen(job, "done"))
        key = self.switch(channel)
        self.wait(lambda: self.seen(key, "error"))
        error = next(e for e in self.events if e["id"] == key)
        self.assertIn("卸载未确认", error["text"])
        self.assertTrue(error["tts_unloaded"])
        self.assertFalse(self.seen(key, "done"))
        self.wait(lambda: any(e["id"] == channel and "卸载未确认" in e.get("text", "") for e in self.events))
        key = self.switch(channel, "restored")
        self.wait(lambda: self.seen(key, "done"))
        self.assertEqual(self.worker.bridge, channel)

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

    def test_manual_load_joins_progress_of_matching_preload_until_ready(self):
        prepared = []
        self.worker.prepared.connect(prepared.append)
        spec = {"name": "progress-start"}
        self.worker.preload("tts", spec)
        self.wait(lambda: bool(prepared))
        self.assertEqual(prepared[0]["event"], "load_progress")
        self.assertEqual(prepared[0]["stage"], "预热语言模型")
        key = self.worker.request("load", kind="tts", manual_tts=True, tts=spec)
        count = len(prepared)
        self.wait(lambda: self.seen(key, "load_progress"))
        self.assertGreaterEqual(self.events[-1]["elapsed"], 1)
        self.assertFalse(self.seen(key, "done"))
        (self.root / "release").touch()
        self.wait(lambda: self.seen(key, "done"))
        self.assertEqual(len(prepared), count)
        self.assertIsNone(self.worker.active)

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
