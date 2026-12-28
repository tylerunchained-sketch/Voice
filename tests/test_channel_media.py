"""Exercise a third-party media transport without accounts, audio devices or network."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from voice.attachments import prepare
from voice.channel import ChannelOutput
from voice.models import CaptureSource, EventKind, PlaybackSink, TurnEnvelope
from voice.runtime import Runtime
from voice.voice_messages import VoiceMessages


class AttachmentHooks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.item = dict(name="../secret.txt", size=4, id="local-file", url="https://example.invalid/untrusted")
        self.event = dict(channel="room", attachments=[self.item])

    async def test_use_only_the_selected_hook_and_never_fetch_the_item_url(self):
        async def chunks(event, item):
            self.assertEqual((event["channel"], item["id"]), ("room", "local-file"))
            yield b"ab"
            yield b"cd"

        channel = SimpleNamespace(attachment_chunks=chunks,
                                  attachment_link=AsyncMock(return_value="https://example.invalid/verified"))
        client = Mock()
        for mode in ("summary", "local", "links"):
            text, paths, warnings = await prepare(self.event, mode, self.directory, channel, client=client)
            self.assertFalse(warnings)
            self.assertEqual("verified" in text, mode == "links")
            self.assertNotIn("untrusted", text)
            self.assertEqual(bool(paths), mode == "local")
            if paths:
                self.assertEqual(Path(paths[0]).parent, self.directory)
                self.assertEqual(Path(paths[0]).read_bytes(), b"abcd")
        channel.attachment_link.assert_awaited_once_with(self.event, self.item)
        self.assertEqual(len(list(self.directory.iterdir())), 1)
        client.stream.assert_not_called()

    async def test_reject_bad_links_invalid_or_truncated_streams_and_missing_hooks(self):
        for url in ("file:///private.txt", "https://secret@example.invalid/a", "http://example.invalid"):
            source = SimpleNamespace(attachment_link=AsyncMock(return_value=url))
            text, _, warnings = await prepare(self.event, "links", self.directory, source)
            self.assertTrue(warnings)
            self.assertNotIn(url, text)
        for block in (b"abc", b"abcde", "text"):
            async def chunks(event, item):
                yield block

            source = SimpleNamespace(attachment_chunks=chunks)
            _, paths, warnings = await prepare(self.event, "local", self.directory, source)
            self.assertTrue(warnings)
            self.assertFalse(paths)
        self.assertTrue((await prepare(self.event, "local", self.directory, object()))[2])
        self.assertFalse(list(self.directory.iterdir()))

    async def test_cancel_closes_provider_and_removes_partial_file(self):
        started, closed = asyncio.Event(), asyncio.Event()

        async def chunks(event, item):
            try:
                yield b"x"
                started.set()
                await asyncio.Event().wait()
            finally:
                closed.set()

        source = SimpleNamespace(attachment_chunks=chunks)
        task = asyncio.create_task(prepare(self.event, "local", self.directory, source))
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(closed.is_set())
        self.assertFalse(list(self.directory.iterdir()))

    async def test_connected_channel_fetches_only_configured_room_attachments(self):
        fetched, replies = [], asyncio.Queue()

        async def events():
            yield dict(type="ready")
            for route in ("wrong", "channel"):
                yield dict(self.event, type="text", channel=route, text="question")
            await asyncio.Event().wait()

        async def chunks(event, item):
            fetched.append(event["channel"])
            yield b"file"

        async def send(event):
            replies.put_nowait(event)

        channel = SimpleNamespace(events=events, send_event=send, attachment_chunks=chunks,
                                  attachment_mode="local", attachment_folder=str(self.directory))
        agent = SimpleNamespace(reply=lambda text: "done")
        runtime = Runtime(Mock())
        self.addAsyncCleanup(runtime.close)
        with patch("voice.plugins.load", side_effect=lambda kind, name: channel if kind == "channel" else agent):
            await runtime.receive(dict(action="connect", id=1, channel=dict(name="media"),
                                       agent=dict(name="echo"), asr={}, tts={}))
            self.assertEqual((await asyncio.wait_for(replies.get(), 3))["text"], "done")
        self.assertEqual(fetched, ["channel"])
        self.assertEqual([file.read_bytes() for file in self.directory.iterdir()], [b"file"])


class RecordedMessages(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = asyncio.Queue()
        self.send = AsyncMock()
        self.adapter = VoiceMessages(self.send, self.events.put_nowait, max_seconds=5)
        self.addAsyncCleanup(self.adapter.close)

    def test_incoming_reassembles_to_original_and_commits_once(self):
        pcm = bytes(3250)
        events = list(self.adapter.incoming(pcm))
        self.assertEqual(events.pop(), {"type": "commit"})
        self.assertEqual(b"".join(e["pcm"] for e in events), pcm)
        self.assertTrue(all(e["type"] == "audio" and len(e["pcm"]) <= 1024 for e in events))
        with self.assertRaises(ValueError):
            list(self.adapter.incoming(b"x"))

    async def test_upload_whole_reply_only_after_end_with_independent_buffer_feedback(self):
        channel = SimpleNamespace(send_event=self.adapter.handle)
        sink = ChannelOutput(SimpleNamespace(emit=Mock(), volume=1), channel)
        sink.controller = SimpleNamespace(handle_event=AsyncMock())
        turn = TurnEnvelope("r", 1, CaptureSource.CHANNEL_VOICE, "room", "room", PlaybackSink.CHANNEL)
        sink.start()
        self.addAsyncCleanup(sink.close)
        async with asyncio.timeout(3):
            sink.write_pcm(turn, bytes(4 * 48000))
            await sink.feedback(await self.events.get())
            await sink.wait_writable(turn)
            self.assertEqual(sink.position(turn), 0)
            self.send.assert_not_awaited()
            sink.controller.handle_event.assert_not_awaited()
            sink.finish_audio(turn)
            await sink.feedback(await self.events.get())
            await sink.feedback(await self.events.get())
        self.assertEqual(self.send.await_count, 1)
        self.assertEqual(len(self.send.await_args.args[0]), 4 * 192000)
        self.assertEqual(sink.controller.handle_event.await_args.args[0].kind, EventKind.PLAYBACK_DONE)

    async def test_pause_stop_and_late_events_never_upload_old_data(self):
        handle = self.adapter.handle
        self.assertFalse(await handle(dict(type="text")))
        for gen in (1, 2):
            await handle(dict(type="pcm", gen=gen, pcm=bytes(192 * gen)))
            await handle(dict(type="pause", gen=gen))
            await handle(dict(type="end", gen=gen))
            self.assertEqual(self.events.get_nowait()["type"], "buffered")
            self.send.assert_not_awaited()
            if gen == 1:
                await handle(dict(type="stop", gen=gen))
            await handle(dict(type="resume", gen=gen))
            await handle(dict(type="pcm", gen=1, pcm=bytes(192)))
            await handle(dict(type="end", gen=1))
        self.assertEqual(await asyncio.wait_for(self.events.get(), 1), dict(type="drained", gen=2, ms=2))
        self.send.assert_awaited_once_with(bytes(384))

    async def test_oversize_and_failed_upload_never_acknowledge_delivery(self):
        handle = self.adapter.handle
        await handle(dict(type="pcm", gen=1, pcm=bytes(6 * 192000)))
        self.assertTrue(self.events.get_nowait()["failed"])
        self.send.assert_not_awaited()
        self.send.side_effect = OSError("upload failed")
        await handle(dict(type="pcm", gen=2, pcm=bytes(192)))
        self.events.get_nowait()
        await handle(dict(type="end", gen=2))
        self.assertTrue((await asyncio.wait_for(self.events.get(), 1))["failed"])

    async def test_disconnect_cancels_upload(self):
        active = asyncio.Event()

        async def slow_upload(data):
            active.set()
            await asyncio.Event().wait()

        self.send.side_effect = slow_upload
        await self.adapter.handle(dict(type="pcm", gen=1, pcm=bytes(192)))
        self.events.get_nowait()
        await self.adapter.handle(dict(type="end", gen=1))
        await asyncio.wait_for(active.wait(), 1)
        await self.adapter.close()
        self.assertTrue(self.events.empty())
