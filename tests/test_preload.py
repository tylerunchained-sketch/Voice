"""Startup warming must not hold the recording, foreground or channel queue."""
import asyncio
import threading
import unittest
from unittest.mock import Mock, patch

from voice.breeze import Breeze
from voice.runtime import Runtime


class Loader:
    def __init__(self, *, fail=False):
        self.ready = asyncio.Event()
        self.opening = asyncio.Event()
        self.closed = self.starts = 0
        self.audio = []
        self.fail = fail

    async def start(self):
        self.starts += 1
        self.opening.set()
        await self.ready.wait()
        if self.fail:
            raise RuntimeError("model failed")

    async def close(self):
        self.closed += 1

    async def transcribe_chunk(self, pcm, context):
        self.audio.append(pcm)
        return [("", "第一句话")]


class WarmupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = []
        self.host = Runtime(self.events.append)
        self.addAsyncCleanup(self.host.close)
        self.input = self.enterContext(patch("voice.capture.sd.RawInputStream"))
        self.asr = Loader()
        self.tts = Loader()
        self.models = {"voice": self.tts, "words": self.asr}
        self.load = self.enterContext(patch("voice.plugins.load", side_effect=lambda kind, name: self.models[name]))

    async def warm(self, key, kind, name):
        await self.host.receive(dict(id=key, action="preload", kind=kind, **{kind: {"name": name}}))
        await asyncio.wait_for(self.models[name].opening.wait(), 2)
        return self.host._preloads[key][2]

    async def test_transcripts_preserve_onset_during_two_parallel_preloads(self):
        first = await self.warm(1, "asr", "words")
        second = await self.warm(2, "tts", "voice")
        self.assertFalse(first.done())
        self.assertFalse(second.done())
        self.input.assert_not_called()
        await self.host.receive(dict(id="alt", action="dictate", asr={"name": "words"}))
        mic, recording = self.host.dictations["alt"]
        self.assertEqual(self.events[-1]["event"], "recording")
        start = b"\x24\x01" * 1600
        mic.feed(start)
        await self.host.receive(dict(id="alt", action="finish"))
        self.tts.ready.set()
        await asyncio.wait_for(second, 2)
        self.assertFalse(recording.done())
        self.assertIn(dict(id=2, event="done"), self.events)
        self.asr.ready.set()
        await asyncio.wait_for(asyncio.gather(first, recording), 2)
        self.assertEqual([e["text"] for e in self.events if e["event"] == "transcript"], ["第一句话"])
        self.assertEqual(b"".join(self.asr.audio), start)
        self.assertEqual(self.load.call_count, 2)
        self.assertIsNone(self.host.current)
        self.assertFalse(self.host._preloads)
        await self.host.receive(dict(id=3, action="unload", kind="asr"))
        await self.host.task
        self.assertEqual((self.asr.closed, self.tts.closed), (1, 0))

    async def test_cancel_does_not_release_another_load_and_error_is_recoverable(self):
        first = await self.warm(1, "asr", "words")
        self.tts.fail = True
        second = await self.warm(2, "tts", "voice")
        await self.host.receive(dict(id=1, action="stop"))
        await asyncio.gather(first, return_exceptions=True)
        self.assertIn(dict(id=1, event="stopped"), self.events)
        self.assertFalse(second.done())
        self.tts.ready.set()
        await asyncio.gather(second, return_exceptions=True)
        self.assertIn(dict(id=2, event="error", text="model failed"), self.events)
        self.assertEqual((self.asr.closed, self.tts.closed), (1, 1))
        other = self.models["other"] = Loader()
        other.ready.set()
        await self.host.receive(dict(id=3, action="load", kind="tts", tts={"name": "other"}))
        await asyncio.wait_for(self.host.task, 2)
        self.assertEqual(self.events[-1]["event"], "done")
        self.assertIs(self.host.bank.slots["tts"][2], other)

    async def test_quit_retires_both_pending_models(self):
        await self.warm(1, "asr", "words")
        await self.warm(2, "tts", "voice")
        await asyncio.wait_for(self.host.close(), 2)
        self.assertEqual((self.asr.closed, self.tts.closed), (1, 1))
        self.assertFalse(self.host.bank.slots or self.host._preloads)

    async def test_idle_preference_change_does_not_supersede_inflight_model(self):
        self.asr.supports_idle_release = True
        task = await self.warm(1, "asr", "words")
        await self.host.receive(dict(id=0, action="idle_policy", kind="asr", engine="words", minutes=5))
        await self.host.receive(dict(id="new", action="dictate", asr=dict(name="words", options=dict(idle_minutes=5))))
        self.assertFalse(task.cancelling())
        mic, done = self.host.dictations["new"]
        mic.feed(bytes(320))
        mic.stop()
        self.asr.ready.set()
        await asyncio.wait_for(done, 2)
        self.assertEqual(self.asr.starts, 1)
        self.assertEqual(self.host.bank._idle[id(self.asr)].seconds, 300)

    async def test_preencode_voice_only_on_own_service(self):
        for external in (True, False):
            with self.subTest(external=external):
                engine = Breeze()
                engine.reference = ("example.wav", "示例")
                engine.http = Mock(external=external, ws_port=-1)
                await engine.start()
                engine.http.start.assert_called_once()
                self.assertEqual(engine.http.ensure_voice.call_count, 0 if external else 1)
                await engine.close()

    async def test_incoming_preload_waits_for_the_entire_utterance(self):
        self.asr.ready.set()
        await self.host.receive(dict(id="capture", action="dictate", asr={"name": "words"}))
        mic, recording = self.host.dictations["capture"]
        await asyncio.wait_for(self.asr.opening.wait(), 2)
        other = self.models["other"] = Loader()
        await self.host.receive(dict(id=11, action="preload", kind="asr", asr={"name": "other"}))
        task = self.host._preloads[11][2]
        await asyncio.sleep(.02)
        self.assertFalse(other.opening.is_set())
        mic.feed(bytes(3200))
        await self.host.receive(dict(id="capture", action="finish"))
        await asyncio.wait_for(recording, 2)
        self.assertTrue(self.asr.audio)
        other.ready.set()
        await asyncio.wait_for(task, 2)
        self.assertIs(self.host.bank.slots["asr"][2], other)

    async def test_foreground_supersedes_preload_and_late_preload_does_not_replace_load(self):
        for action, kind, old in (("load", "asr", "words"), ("unload", "tts", "voice")):
            warming = await self.warm(1, kind, old)
            selected = self.models["new"] = Loader()
            await self.host.receive(dict(id=2, action=action, kind=kind, **{kind: {"name": "new"}}))
            if action == "load":
                await asyncio.wait_for(selected.opening.wait(), 2)
                await self.host.receive(dict(id=9, action="preload", kind=kind, **{kind: {"name": old}}))
                self.assertIn(dict(id=9, event="stopped"), self.events)
                selected.ready.set()
            await asyncio.wait_for(self.host.task, 2)
            self.assertTrue(warming.cancelled())
            self.assertEqual(self.models[old].closed, 1)
            if action == "load":
                self.assertIs(self.host.bank.slots[kind][2], selected)
            else:
                self.assertNotIn(kind, self.host.bank.slots)

    async def test_repeated_stop_then_exit_waits_for_slow_cleanup(self):
        closing, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def cleanup():
            closing.set()
            await release.wait()
            closed.set()

        self.asr.close = cleanup
        await self.warm(1, "asr", "words")
        await self.host.receive(dict(id=1, action="stop"))
        await asyncio.wait_for(closing.wait(), 2)
        await self.host.receive(dict(id=1, action="stop"))
        quit_task = asyncio.create_task(self.host.close())
        await asyncio.sleep(.02)
        release.set()
        await asyncio.wait_for(quit_task, 2)
        self.assertTrue(closed.is_set())
        self.assertFalse(self.host._preloads)

    async def test_cancel_reference_preparation_aborts_inflight_request(self):
        opened, release = threading.Event(), threading.Event()

        def encode(*args, **kwargs):
            opened.set()
            release.wait(5)

        engine = Breeze()
        engine.reference = ("ref.wav", "voice")
        engine.http = Mock(external=False, ws_port=-1)
        engine.http.ensure_voice.side_effect = encode
        engine.http.abort_active_request.side_effect = release.set
        task = asyncio.create_task(engine.start())
        self.assertTrue(await asyncio.to_thread(opened.wait, 1))
        task.cancel()
        try:
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            self.assertTrue(release.is_set())
        finally:
            release.set()
            await engine.close()
        engine = Breeze()
        engine.reference = ("   ", "test")
        engine.http = Mock(external=False, ws_port=-1)
        await engine.start()
        engine.http.ensure_voice.assert_not_called()
        await engine.close()

    def test_outdoor_seconds_are_used_and_obsolete_null_is_tolerated(self):
        from voice.conversation import Conversation

        for value, expected in ((25.5, 25.5), (None, 25), ("", 25), ("28", 28)):
            request = dict(action="live", audio=dict(outdoor=True, outdoor_window=value))
            self.assertEqual(Conversation(self.host, request).outdoor.window_s, expected)
