import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import aclosing, suppress
from dataclasses import replace
import http.server
import json
from pathlib import Path
import shutil
import socketserver
import tempfile
import threading
import time
import unittest
from unittest import mock

import numpy as np
from websockets.asyncio.client import ClientConnection, connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from turn_fixtures import DEFAULT_PROFILES, VOICE
from voice import breeze_client
from voice.breeze_ws import BreezeWSClient
from voice.breeze_protocol import BREEZE_PROTOCOL
from voice.models import CHAT_DELIVERY, CHAT_TONES, EventKind, PlaybackSink, SpeechPiece, TurnEnvelope
from voice.voice_protocol import VoiceProtocolParser, plan_chat_speech


class _FakeBreezeState:
    def __init__(self):
        self.voices: list[dict] = []
        self.speech_payloads: list[dict] = []
        self.pcm_chunks: list[bytes] = []
        self.chunk_delay: float = 0.0
        self.busy_once: bool = False
        self.upload_count: int = 0
        self.stream_started = threading.Event()


def _make_fake_handler(state: _FakeBreezeState):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            return

        def do_GET(self):
            if self.path == "/health":
                body = json.dumps({"status": "ok", "sample_rate": 24000, "ws_port": 0}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/v1/voices":
                body = json.dumps(state.voices).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_error(404)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b""
            if self.path == "/v1/voices":
                state.upload_count += 1
                text = raw.decode("latin1")
                marker = 'name="name"\r\n\r\n'
                idx = text.find(marker)
                name = text[idx + len(marker) :].split("\r\n", 1)[0] if idx >= 0 else f"v_{state.upload_count}"
                entry = {"id": name, "saved": True}
                state.voices.append(entry)
                body = json.dumps(entry).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/v1/audio/speech":
                payload = json.loads(raw.decode("utf-8"))
                state.speech_payloads.append(payload)
                if state.busy_once:
                    state.busy_once = False
                    body = b'{"error":"busy"}'
                    self.send_response(409)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                self.send_response(200)
                self.send_header("Content-Type", "audio/pcm")
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("X-Sample-Rate", "24000")
                self.send_header("X-Sample-Format", "s16le")
                self.end_headers()
                state.stream_started.set()
                try:
                    for chunk in state.pcm_chunks:
                        if state.chunk_delay > 0:
                            time.sleep(state.chunk_delay)
                        self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii"))
                        self.wfile.write(chunk)
                        self.wfile.write(b"\r\n")
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except OSError:
                    self.close_connection = True
                return

            self.send_error(404)

    return Handler


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


class _DummyProc:
    def poll(self):
        return None


class BreezeClientUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix="breeze_unit_"))
        self.ref_wav = self.tmpdir / "ref.wav"
        self.ref_wav.write_bytes(b"RIFF" + b"\x00" * 64)
        self.state = _FakeBreezeState()
        self.server = _ThreadedHTTPServer(("127.0.0.1", 0), _make_fake_handler(self.state))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

        self.client = breeze_client.BreezeTTSClient(
            breeze_dir=self.tmpdir,
            port=self.port,
            cpu=True,
            voices_dir=self.tmpdir / "voices",
            log_path=self.tmpdir / "breeze.log",
        )
        self.client._proc = _DummyProc()
        self.client._ready = True

    def tearDown(self):
        self.client._ready = False
        self.client._proc = None
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_start_spawns_breeze_at_above_normal_priority(self):
        client = breeze_client.BreezeTTSClient(
            breeze_dir=self.tmpdir, port=self.port, ws_port=-1, cpu=True,
            voices_dir=self.tmpdir / "voices", log_path=self.tmpdir / "breeze.log",
        )
        with mock.patch.object(client, "is_available", return_value=True), \
             mock.patch.object(breeze_client, "WindowsJob") as job, \
             mock.patch.object(breeze_client, "socket") as socket_module, \
             mock.patch.object(breeze_client.http.client, "HTTPConnection") as connection:
            listener = socket_module.socket
            listener.return_value.__enter__.return_value.connect_ex.return_value = 1
            job.return_value.spawn.return_value.poll.return_value = None
            response = connection.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b'{"status":"ok","sample_rate":24000}'
            try:
                client.start()
            finally:
                client.stop()

        spawn = job.return_value.spawn
        spawn.assert_called_once()
        self.assertEqual(spawn.call_args.args[0][0], str(client.executable))
        self.assertEqual(spawn.call_args.kwargs["priority_class"], breeze_client.ABOVE_NORMAL_PRIORITY_CLASS)

    def test_odd_byte_pcm_alignment_and_chat_delivery(self):
        samples = np.array([0, 16384, -16384, 32767, -32768, 8192], dtype="<i2")
        raw = samples.tobytes()
        # Split on odd byte boundaries to force trailing-byte reassembly.
        self.state.pcm_chunks = [raw[:3], raw[3:7], raw[7:]]

        out = list(self.client.stream_speech("普通测试句子。", str(self.ref_wav), "参考文本"))
        joined = np.concatenate([a for a, _, _ in out])
        self.assertEqual(len(joined), len(samples))
        np.testing.assert_allclose(joined, samples.astype(np.float32) / 32768.0, atol=1e-6)
        for text in ("[笑] 你居然还记得。", "(sigh) Slow down."):
            list(self.client.stream_speech(text, str(self.ref_wav), "参考文本"))
        for payload in self.state.speech_payloads:
            self.assertEqual(payload["instructions"], CHAT_DELIVERY)
            self.assertEqual((payload["cfg_scale"], payload["temperature"], payload["top_k"], payload["top_p"]),
                             (1.0, 0.78, 50, 1.0))
            self.assertEqual(payload["split_chars"], 4096)
            self.assertEqual(payload["max_new_tokens"], breeze_client.DEFAULT_BREEZE_MAX_NEW_TOKENS)

    def test_http_piece_boundaries_match_the_parser_not_network_chunks(self):
        self.state.pcm_chunks = [bytes(2400), bytes(2400)]
        pieces, _ = plan_chat_speech("先说结论，这是一段用来验证连读、分句和语气变化的测试文本。" * 20)
        self.assertGreater(len(pieces), 1)
        for index, text in enumerate(pieces):
            self.assertTrue(list(self.client.stream_piece(
                SpeechPiece(text, index=index), str(self.ref_wav), "参考文本")))
        requests = self.state.speech_payloads
        self.assertEqual([request["seed"] for request in requests], list(range(42, 42 + len(pieces))))
        self.assertEqual([request["input"] for request in requests], pieces)
        self.assertEqual(self.state.upload_count, 1)

    def test_truncated_odd_byte_raises(self):
        self.state.pcm_chunks = [b"\x01\x02\x03"]
        with self.assertRaises(RuntimeError):
            list(self.client.stream_speech("你好", str(self.ref_wav), "参考文本"))

    def test_voice_cache_and_invalidation(self):
        v1 = self.client.ensure_voice(str(self.ref_wav), "文本 A")
        v2 = self.client.ensure_voice(str(self.ref_wav), "文本 A")
        self.assertEqual(v1, v2)
        self.assertEqual(self.state.upload_count, 1)

        # Simulate fresh client instance hitting server's GET /v1/voices persisted list,
        # including Windows "Copy as path" quotes and trailing newline in transcript.
        self.client._voices.clear()
        v3 = self.client.ensure_voice(f'"{self.ref_wav}"', "  文本 A\n")
        self.assertEqual(v3, v1)
        self.assertEqual(self.state.upload_count, 1)

        # Transcript change produces a new hash and re-uploads.
        v4 = self.client.ensure_voice(str(self.ref_wav), "文本 B")
        self.assertNotEqual(v4, v1)
        self.assertEqual(self.state.upload_count, 2)

    def test_409_retry_and_midstream_abort(self):
        pcm = (np.zeros(1200, dtype="<i2")).tobytes()
        self.state.pcm_chunks = [pcm]
        self.state.busy_once = True
        chunks = list(self.client.stream_speech("重试测试", str(self.ref_wav), "参考文本"))
        self.assertEqual(len(chunks), 1)
        self.assertEqual(len(self.state.speech_payloads), 2)

        # Mid-stream abort must unblock quickly.
        self.state.pcm_chunks = [pcm] * 10
        self.state.chunk_delay = 0.5
        self.state.stream_started.clear()
        got = []
        done = threading.Event()

        def _consume():
            for item in self.client.stream_speech(
                "打断测试", str(self.ref_wav), "参考文本", request_tag=("desktop", 4),
            ):
                got.append(item)
            done.set()

        t = threading.Thread(target=_consume, daemon=True)
        t.start()
        self.assertTrue(self.state.stream_started.wait(timeout=2.0))
        self.assertFalse(self.client.abort_active_request(request_tag=("desktop", 3)))
        t0 = time.monotonic()
        self.assertTrue(self.client.abort_active_request(request_tag=("desktop", 4)))
        self.assertTrue(done.wait(timeout=1.5))
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertFalse(self.client.abort_active_request())

    def test_desktop_abort_leaves_v2_voice_registration_running(self):
        for tag in (None, "v2_voice"):
            with self.subTest(tag=tag):
                started = threading.Barrier(2, timeout=3)
                release = threading.Barrier(2, timeout=3)

                def ensure_voice(active, ref_audio, ref_text):
                    self.assertEqual(active.tag, tag)
                    started.wait()
                    release.wait()
                    active.check()
                    return "v2-reference"

                with mock.patch.object(self.client, "_ensure_voice", side_effect=ensure_voice), \
                     ThreadPoolExecutor(max_workers=1) as pool:
                    result = pool.submit(self.client.ensure_voice, str(self.ref_wav), "参考文本", request_tag=tag)
                    started.wait()
                    try:
                        self.assertFalse(self.client.abort_active_request(request_tag=("desktop", 4)))
                    finally:
                        release.wait()
                    self.assertEqual(result.result(timeout=3), "v2-reference")

        with self.client._session(request_tag=("desktop", 5)) as active:
            self.assertTrue(self.client.abort_active_request())
            self.assertTrue(active.aborted.is_set())

    def test_desktop_speech_waits_for_finishing_v2_voice_registration(self):
        pcm = (np.zeros(1200, dtype="<i2")).tobytes()
        self.state.pcm_chunks = [pcm]
        started = threading.Event()
        release = threading.Event()

        orig_ensure = self.client._ensure_voice

        def slow_ensure(active, ref_audio, ref_text):
            if active.tag is None:
                started.set()
                release.wait(timeout=3)
            return orig_ensure(active, ref_audio, ref_text)

        with mock.patch.object(self.client, "_ensure_voice", side_effect=slow_ensure), \
             ThreadPoolExecutor(max_workers=2) as pool:
            v2_future = pool.submit(self.client.ensure_voice, str(self.ref_wav), "参考文本")
            self.assertTrue(started.wait(timeout=2.0))
            desktop_future = pool.submit(
                lambda: list(self.client.stream_speech("排队等待", str(self.ref_wav), "参考文本", request_tag=("desktop", 9)))
            )
            time.sleep(0.08)
            release.set()
            self.assertTrue(v2_future.result(timeout=3))
            chunks = desktop_future.result(timeout=3)
            self.assertEqual(len(chunks), 1)


def envelope(gen, profile="casual"):
    return TurnEnvelope(f"turn-{gen}", gen, VOICE, profile,
                        DEFAULT_PROFILES[profile].discord_channel_id, PlaybackSink.DISCORD)


async def empty():
    for piece in ():
        yield piece


async def collect(stream):
    return [delta async for delta in stream]


class BreezeWebSocketProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_breeze_still_times_out_when_waiting_for_audio(self):
        async def server(ws):
            await ws.send(json.dumps({"type": "ready", "sample_rate": 24000, "format": "s16le"}))
            start = json.loads(await ws.recv())
            await ws.send(json.dumps({"type": "started", "voice_id": start["voice_id"]}))
            await ws.recv()  # accept flush, but never produce any audio
            await ws.wait_closed()

        async with serve(server, "127.0.0.1", 0) as listener:
            http = mock.Mock(ws_port=listener.sockets[0].getsockname()[1])
            http.ensure_voice.return_value = "cached-reference"
            client = BreezeWSClient(http, "ref.wav", "Reference", timeout=0.5)
            try:
                with self.assertRaises(TimeoutError):
                    await collect(client.stream_turn(envelope(1), SpeechPiece("No audio."), empty()))
                self.assertFalse(await client.prepare(1))
            finally:
                await client.close()

    async def test_slow_playback_does_not_kill_a_healthy_pcm_stream(self):
        resume = asyncio.Event()
        packets = [bytes([i, 0]) * 4096 for i in range(32)]

        def fast_clock(*args, **kwargs):
            # Exercise the library's default heartbeat in milliseconds if enabled.
            kwargs.setdefault("ping_interval", 0.05)
            kwargs.setdefault("ping_timeout", 0.08)
            return connect(*args, **kwargs)

        async def server(ws):
            await ws.send(json.dumps({"type": "ready", "sample_rate": 24000, "format": "s16le"}))
            with suppress(ConnectionClosed):
                async for raw in ws:
                    msg = json.loads(raw)
                    if msg["type"] == "start":
                        await ws.send(json.dumps({"type": "started", "voice_id": msg["voice_id"]}))
                    elif msg["type"] == "flush":
                        await ws.send(json.dumps({"type": "speaking", "text": msg["text"]}))
                        for packet in packets:
                            await ws.send(packet)
                    elif msg["type"] == "end":
                        await resume.wait()
                        await ws.send(json.dumps({"type": "done"}))

        async with serve(server, "127.0.0.1", 0, ping_interval=None) as listener:
            http = mock.Mock(ws_port=listener.sockets[0].getsockname()[1])
            http.ensure_voice.return_value = "cached-reference"
            client = BreezeWSClient(http, "ref.wav", "Reference", timeout=2)
            received = []
            try:
                with mock.patch("voice.breeze_ws.connect", side_effect=fast_clock):
                    async for event in client.stream_turn(envelope(1), SpeechPiece("Long reply."), empty()):
                        if event.kind == EventKind.PCM:
                            received.append(event.pcm)
                            if len(received) == 1:
                                # Let the bounded receive queue fill while the sink is paused.
                                await asyncio.sleep(0.35)
                                resume.set()
                self.assertEqual(event.kind, EventKind.TTS_DONE)
                self.assertEqual(received, packets)
            finally:
                resume.set()
                await client.close()

    async def test_cfg_is_fixed_per_reply_and_reuses_voice(self):
        received = []
        connection_count = 0

        async def server(socket):
            nonlocal connection_count
            connection_count += 1
            await socket.send(json.dumps({"type": "ready", "sample_rate": 24000, "format": "s16le"}))
            with suppress(ConnectionClosed):
                async for raw in socket:
                    message = json.loads(raw)
                    received.append(message)
                    kind = message["type"]
                    if kind == "start":
                        await socket.send(json.dumps({"type": "started", "voice_id": message["voice_id"]}))
                    elif kind == "flush":
                        await socket.send(json.dumps({"type": "speaking", "text": message["text"]}))
                        await socket.send(b"\x01\x00")
                    elif kind == "end":
                        await socket.send(json.dumps({"type": "done"}))

        async def later_cue():
            yield SpeechPiece("(laugh) A later cue.")

        async with serve(server, "127.0.0.1", 0) as listener:
            port = listener.sockets[0].getsockname()[1]
            http = mock.Mock(ws_port=port)
            http.ensure_voice.return_value = "cached-reference"
            client = BreezeWSClient(http, "ref.wav", "Reference", timeout=2)
            cases = [("Plain start.", CHAT_DELIVERY), ("[笑] Hello.", CHAT_DELIVERY),
                     ("A reminder.", "Speak softly.")]
            try:
                for i, (text, direction) in enumerate(cases, 1):
                    with self.subTest(text=text, direction=direction):
                        rest = later_cue() if i == 1 else empty()
                        events = await collect(client.stream_turn(
                            envelope(i, "engineering"), SpeechPiece(text, direction=direction), rest, seed=i,
                        ))
                        self.assertEqual(events[-1].kind, EventKind.TTS_DONE)
                        start = next(item for item in received if item["type"] == "start")
                        self.assertEqual(start["voice_id"], "cached-reference")
                        self.assertEqual((start["instruction"], start["seed"]), (direction or "", i))
                        self.assertEqual(
                            (start["cfg_scale"], start["temperature"], start["top_k"], start["top_p"]),
                            (1.0, 0.78, 50, 1.0),
                        )
                        self.assertEqual(start["split_chars"], 4096)
                    received.clear()
                for i, (cue, override, expected, expected_text) in enumerate([
                    ("长叹", None, 43, "又得重来。[叹气]算了，明天再弄吧。"),
                    ("调侃笑", None, 43, "你还真信了？[笑]我就随口一说。"),
                    ("笑", None, 42, "你还真信了？[笑]我就随口一说。"),
                    ("长叹", 0, 0, "又得重来。[叹气]算了，明天再弄吧。"),
                    ("叹气", None, 42, "又得重来。 [叹气] 算了，明天再弄吧。"),
                ], 4):
                    parser = VoiceProtocolParser(protocol=BREEZE_PROTOCOL)
                    before, after = ("你还真信了？", "我就随口一说。") if "笑" in cue else ("又得重来。", "算了，明天再弄吧。")
                    first, = parser.feed(f"<!-- tone: 自然 2 -->{before}<!-- cue: [{cue}] -->{after}").pieces
                    events = await collect(client.stream_turn(envelope(i), first, empty(), seed=override))
                    self.assertEqual(events[-1].kind, EventKind.TTS_DONE)
                    self.assertEqual(received[0]["seed"], expected)
                    self.assertEqual(received[0]["instruction"], CHAT_DELIVERY)
                    self.assertEqual(received[1]["text"], expected_text)
                    received.clear()
                self.assertEqual(connection_count, 1)
                http.ensure_voice.assert_called_once_with("ref.wav", "Reference")
            finally:
                await client.close()

    async def test_fixed_direction_and_piece_boundaries_between_pcm_chunks(self):
        first = SpeechPiece("First sentence.", direction="Speak softly.")
        second = SpeechPiece("Second sentence.", core_point=True, direction="Speak briskly.")
        third = SpeechPiece("Third sentence.", direction=second.direction)
        pcm = [b"\x01\x00", b"\x02\x00" * 2, b"\x03\x00" * 3, b"\x04\x00" * 2]

        async def server(ws):
            await ws.send(json.dumps({"type": "ready", "sample_rate": 24000, "format": "s16le"}))
            start = json.loads(await ws.recv())
            self.assertEqual(start["type"], "start")
            self.assertEqual(start["instruction"], first.direction)
            await ws.send(json.dumps({"type": "started", "voice_id": start["voice_id"]}))
            self.assertEqual(json.loads(await ws.recv()), {"type": "flush", "text": first.text})
            await ws.send(json.dumps({"type": "speaking", "text": first.text}))
            await ws.send(pcm[0])
            self.assertEqual(json.loads(await ws.recv()), {"type": "flush", "text": second.text})
            # The second flush holds the slot until its own speaking marker.
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(ws.recv(), 0.05)
            await ws.send(pcm[1])
            await ws.send(json.dumps({"type": "speaking", "text": second.text}))
            await ws.send(pcm[2])
            self.assertEqual(json.loads(await ws.recv()), {"type": "flush", "text": third.text})
            await ws.send(json.dumps({"type": "speaking", "text": third.text}))
            await ws.send(pcm[3])
            self.assertEqual(json.loads(await ws.recv()), {"type": "end"})
            await ws.send(json.dumps({"type": "done"}))

        async def rest():
            yield second
            yield third

        async with serve(server, "127.0.0.1", 0) as listener:
            http = mock.Mock(ws_port=listener.sockets[0].getsockname()[1])
            http.ensure_voice.return_value = "cached-reference"
            client = BreezeWSClient(http, "ref.wav", "Reference", timeout=2)
            try:
                events = await collect(client.stream_turn(
                    envelope(1), first, rest(), direction="Fallback opening direction.",
                ))
            finally:
                await client.close()

        self.assertEqual([event.kind for event in events], [
            EventKind.SPEAKING, EventKind.PCM, EventKind.PCM, EventKind.PIECE_DONE,
            EventKind.SPEAKING, EventKind.PCM, EventKind.PIECE_DONE,
            EventKind.SPEAKING, EventKind.PCM, EventKind.PIECE_DONE, EventKind.TTS_DONE,
        ])
        self.assertEqual([(event.piece.index, event.pcm) for event in events if event.kind == EventKind.PCM],
                         list(zip((0, 0, 1, 2), pcm)))
        self.assertEqual([event.piece for event in events if event.kind == EventKind.PIECE_DONE], [
            replace(first, index=0, start_byte=0, end_byte=6),
            replace(second, index=1, start_byte=6, end_byte=12),
            replace(third, index=2, start_byte=12, end_byte=16),
        ])

    async def test_retire_between_flushes_starts_next_generation_cleanly(self):
        first_received = asyncio.Event()
        resume_sender = asyncio.Event()
        attempts = []
        connections = []
        send = ClientConnection.send

        async def pause_after_flush(socket, raw):
            message = json.loads(raw)
            attempts.append(message)
            await send(socket, raw)
            if message.get("text") == "Opening.":
                await resume_sender.wait()

        async def server(ws):
            received = []
            connections.append(received)
            await ws.send(json.dumps({"type": "ready", "sample_rate": 24000, "format": "s16le"}))
            with suppress(ConnectionClosed):
                async for raw in ws:
                    message = json.loads(raw)
                    received.append(message)
                    if message["type"] == "start":
                        await ws.send(json.dumps({"type": "started", "voice_id": message["voice_id"]}))
                    elif message["type"] == "flush":
                        await ws.send(json.dumps({"type": "speaking", "text": message["text"]}))
                        await ws.send(b"\x01\x00")
                        first_received.set()
                    elif message["type"] == "end":
                        await ws.send(json.dumps({"type": "done"}))

        async def rest():
            yield SpeechPiece("Retired text.", direction="Retired direction.")

        async with serve(server, "127.0.0.1", 0) as listener:
            http = mock.Mock(ws_port=listener.sockets[0].getsockname()[1])
            http.ensure_voice.return_value = "cached-reference"
            client = BreezeWSClient(http, "ref.wav", "Reference", timeout=2)
            try:
                with mock.patch.object(ClientConnection, "send", pause_after_flush):
                    async with aclosing(client.stream_turn(
                        envelope(1), SpeechPiece("Opening.", direction="Original direction."), rest(),
                    )) as old:
                        self.assertEqual((await anext(old)).kind, EventKind.SPEAKING)
                        self.assertEqual((await anext(old)).kind, EventKind.PCM)
                        await asyncio.wait_for(first_received.wait(), 2)
                        self.assertTrue(await client.cancel_and_retire(1))
                        resume_sender.set()
                        new = envelope(2)
                        events = await collect(client.stream_turn(
                            new, SpeechPiece("Next generation.", direction="New direction."), empty(),
                        ))
                        self.assertEqual(await collect(old), [])
            finally:
                await client.close()

        self.assertEqual(len(connections), 2)
        self.assertEqual([item["type"] for item in connections[0]], ["start", "flush"])
        self.assertEqual([item["type"] for item in connections[1]], ["start", "flush", "end"])
        self.assertEqual(connections[1][0]["instruction"], "New direction.")
        self.assertNotIn({"type": "flush", "text": "Retired text."}, attempts)
        self.assertTrue(all(event.playback_gen_id == new.playback_gen_id for event in events))
        self.assertEqual(events[-1].kind, EventKind.TTS_DONE)
        http.ensure_voice.assert_called_once()

    async def test_only_known_tones_can_change_direction_and_restore_it(self):
        received = []

        async def server(ws):
            await ws.send(json.dumps({"type": "ready", "sample_rate": 24000, "format": "s16le"}))
            with suppress(ConnectionClosed):
                async for raw in ws:
                    msg = json.loads(raw)
                    received.append(msg)
                    kind = msg["type"]
                    if kind == "start":
                        await ws.send(json.dumps({"type": "started", "voice_id": msg["voice_id"]}))
                    elif kind == "instruction":
                        await ws.send(json.dumps({"type": "instruction_set"}))
                    elif kind == "flush":
                        await ws.send(json.dumps({"type": "speaking", "text": msg["text"]}))
                        await ws.send(b"\x01\x00")
                    elif kind == "end":
                        await ws.send(json.dumps({"type": "done"}))

        parser = VoiceProtocolParser(protocol=BREEZE_PROTOCOL)
        raw = ("平常。<!-- tone: 低落 2 -->失落。再叹口气。恢复。<!-- tone: 轻快 -->走吧。"
               "然后。<!-- tone: 自然 | 尾音放轻 -->回家吧。")
        parsed = [piece for c in raw for piece in parser.feed(c).pieces] + list(parser.finish().pieces)

        async def rest():
            yield SpeechPiece("Second.", direction=None)
            yield SpeechPiece("Third.", direction="Brisk")
            yield SpeechPiece("Fourth.", direction="")
            for piece in parsed:
                yield piece
            yield SpeechPiece("接着说。", direction=CHAT_DELIVERY)

        async with serve(server, "127.0.0.1", 0) as listener:
            http = mock.Mock(ws_port=listener.sockets[0].getsockname()[1])
            http.ensure_voice.return_value = "cached-reference"
            client = BreezeWSClient(http, "ref.wav", "Reference", timeout=2)
            try:
                events = await collect(client.stream_turn(
                    envelope(1), SpeechPiece("First.", direction=None), rest(),
                    direction="Soft",
                ))
            finally:
                await client.close()

        self.assertEqual(events[-1].kind, EventKind.TTS_DONE)
        seq = [(m["type"], m.get("instruction") if m["type"] in ("start", "instruction") else m.get("text"))
               for m in received]
        self.assertEqual(seq, [
            ("start", "Soft"),
            ("flush", "First."),
            ("flush", "Second."),
            ("flush", "Third."),
            ("flush", "Fourth."),
            ("instruction", CHAT_DELIVERY),
            ("flush", "平常。"),
            ("instruction", CHAT_TONES["低落"]),
            ("flush", "失落。再叹口气。"),
            ("instruction", CHAT_DELIVERY),
            ("flush", "恢复。"),
            ("instruction", CHAT_TONES["轻快"]),
            ("flush", "走吧。"),
            ("instruction", CHAT_DELIVERY),
            ("flush", "然后。"),
            ("instruction", CHAT_DELIVERY + "尾音放轻。"),
            ("flush", "回家吧。"),
            ("instruction", CHAT_DELIVERY),
            ("flush", "接着说。"),
            ("end", None),
        ])


class ReuseTests(unittest.IsolatedAsyncioTestCase):
    async def test_wakeup_prepares_the_requesting_owners_current_voice_not_a_deleted_reference(self):
        from voice.runtime import BridgeContext, Runtime
        from voice.conversation import ChannelSession

        runtime = Runtime(mock.Mock())
        self.addAsyncCleanup(runtime.close)
        first = dict(root="fixture", ref_audio="old.wav", ref_text="旧", idle_minutes=1, ws_port=-1)
        updated = dict(first, ref_audio="new.wav", ref_text="新", temperature=.65)
        selected = dict(updated, ref_language="en", ref_audio_en="english.wav", ref_text_en="English")
        spec = dict(name="breeze", options=first)
        session = ChannelSession(BridgeContext(runtime, 8), dict(action="connect", tts=spec))
        self.addAsyncCleanup(session.bank.close)
        http = breeze_client.BreezeTTSClient
        self.enterContext(mock.patch.object(http, "start"))
        self.enterContext(mock.patch.object(http, "stop"))
        self.enterContext(mock.patch.object(http, "is_running", return_value=True))
        registrations = []

        def register(audio, text, **kwargs):
            if registrations and audio == "old.wav":
                raise FileNotFoundError("old reference removed")
            registrations.append((audio, text))

        self.enterContext(mock.patch.object(http, "ensure_voice", side_effect=register))
        engine = await runtime.bank.get("tts", spec)
        self.assertIs(engine, await session.bank.get("tts", spec))
        self.assertIs(engine, await runtime.bank.get("tts", dict(name="breeze", options=updated)))
        session.update_breeze_reference(selected)
        idle = runtime.bank._idle[id(engine)]

        async def expire():
            idle._expire()
            await idle._release

        await expire()
        async with session.bank.output_lock(engine, breeze_options=session.speech.breeze_options):
            self.assertEqual(engine.reference, ("english.wav", "English"))
        await expire()
        async with runtime.bank.output_lock(engine):
            self.assertEqual(engine.reference, ("new.wav", "新"))
            self.assertEqual(engine.http.sampling["temperature"], .65)
        await expire()
        self.assertIs(engine, await runtime.bank.get("tts", dict(name="breeze", options=selected)))
        self.assertEqual(registrations, [("old.wav", "旧"), ("english.wav", "English"),
                                         ("new.wav", "新"), ("english.wav", "English")])

    async def test_idle_timeout_and_reference_are_not_server_identity(self):
        from voice.breeze import same_server
        from voice.conversation import ChannelSession
        from voice.runtime import BridgeContext, Runtime

        before = dict(root="fixture", ref_audio="A.wav", ref_text="A")
        after = dict(before, idle_minutes=5, temperature=.7, ref_audio="B.wav", ref_text="B")
        self.assertTrue(same_server(before, after))
        self.assertFalse(same_server(before, dict(after, port=28100)))
        runtime = Runtime(mock.Mock())
        session = ChannelSession(BridgeContext(runtime, 8), dict(action="connect", tts=dict(name="breeze", options=before)))
        session.update_breeze_reference(after)
        self.assertEqual(session.speech.breeze_options["ref_audio"], "B.wav")

    def test_stop_timeout_retains_process_until_a_successful_wait(self):
        import subprocess

        http = breeze_client.BreezeTTSClient(".")
        proc = http._proc = mock.Mock()
        http._job = mock.Mock()
        proc.wait.side_effect = [subprocess.TimeoutExpired("breeze", 5), 0]
        with self.assertRaises(subprocess.TimeoutExpired):
            http.stop()
        self.assertIs(http._proc, proc)
        proc.close.assert_not_called()
        http.stop()
        self.assertEqual(proc.wait.call_count, 2)
        proc.close.assert_called_once()
        self.assertIsNone(http._proc)

    async def test_connected_channel_switches_next_utterance_without_restarting_or_replacing_current_voice(self):
        from voice.breeze import Breeze, same_server
        from voice.conversation import ChannelSession
        from voice.runtime import BridgeContext, Runtime

        starts = []

        async def server(socket):
            await socket.send('{"type":"ready","sample_rate":24000,"format":"s16le"}')
            with suppress(ConnectionClosed):
                async for raw in socket:
                    msg = json.loads(raw)
                    if msg["type"] == "start":
                        starts.append(msg["voice_id"])
                        await socket.send(json.dumps(dict(type="started", voice_id=msg["voice_id"])))
                    elif msg["type"] == "flush":
                        await socket.send(json.dumps(dict(type="speaking", text=msg["text"])))
                        await socket.send(bytes(4800))
                    elif msg["type"] == "end":
                        await socket.send('{"type":"done"}')

        listener = await self.enterAsyncContext(serve(server, "127.0.0.1", 0))
        zh = dict(external=True, ws_port=listener.sockets[0].getsockname()[1],
                  ref_audio="one.wav", ref_text="你好。")
        en = dict(zh, ref_language="en", ref_audio_en="two.wav", ref_text_en="Hello.")
        self.assertTrue(same_server(zh, en))
        http = breeze_client.BreezeTTSClient
        start = self.enterContext(mock.patch.object(http, "start"))
        self.enterContext(mock.patch.object(http, "is_running", return_value=True))
        register = self.enterContext(mock.patch.object(http, "ensure_voice", side_effect=lambda audio, text: audio))
        runtime = Runtime(mock.Mock())
        runtime.bridge_id = 8
        spec = dict(name="breeze", options=zh)
        session = runtime.bridge = ChannelSession(BridgeContext(runtime, 8), dict(action="connect", tts=spec))
        self.addAsyncCleanup(session.bank.close)
        engine = session.speech.engine = await session.bank.get("tts", spec)
        self.assertIsInstance(engine, Breeze)

        async def switch(options, key=8):
            await runtime.receive(dict(action="breeze_reference", id=key, options=options))

        async def more():
            await switch(en)
            self.assertEqual(engine.reference, ("one.wav", "你好。"))
            yield SpeechPiece("还是中文。")

        for i in range(1, 4):
            if i == 2:
                await switch(zh, key=7)
                await switch(dict(zh, port=28099))
            elif i == 3:
                await switch(zh)
            events = await collect(session.speech.stream_turn(
                envelope(i), SpeechPiece("Hello." if i == 2 else "你好。"), more() if i == 1 else empty()))
            self.assertEqual(events[-1].kind, EventKind.TTS_DONE)
        self.assertEqual(starts, ["one.wav", "two.wav", "one.wav"])
        self.assertEqual([call.args for call in register.call_args_list],
                         [("one.wav", "你好。"), ("two.wav", "Hello."), ("one.wav", "你好。")])
        start.assert_called_once()

    async def test_tuning_shared_model_keeps_per_session_voice_and_inflight_settings(self):
        from voice.breeze import Breeze, same_server
        from voice.engines import Engines

        first = dict(external=True, top_k=32, seed=10, temperature=.79, ref_audio="one", ref_text="A")
        second = dict(first, top_k=51, temperature=.84, seed=11, top_p=.6, cfg_scale=1.2)
        alternate = dict(second, ref_audio="two", ref_text="B")
        self.assertTrue(same_server(first, dict(first, port=28088, ws_port=28089, cpu=False)))
        for key, value in (("port", 28086), ("model", "other"), ("cpu", True), ("external", False)):
            self.assertFalse(same_server(first, {**first, key: value}))

        desktop = Engines()
        channel = Engines(shared=desktop)
        self.addAsyncCleanup(channel.close)
        self.addAsyncCleanup(desktop.close)
        engine = Breeze()
        with mock.patch("voice.plugins.load", return_value=engine) as factory, \
                mock.patch.object(breeze_client.BreezeTTSClient, "start") as start, \
                mock.patch.object(breeze_client.BreezeTTSClient, "is_running", return_value=True), \
                mock.patch.object(breeze_client.BreezeTTSClient, "stop") as stop:
            self.assertIs(engine, await desktop.get("tts", dict(name="breeze", options=first)))
            socket = engine.ws
            async with desktop.output_lock(engine):
                self.assertIs(engine, await channel.get("tts", dict(name="breeze", options=second)))
                self.assertEqual(engine.http.sampling["temperature"], .79)
                self.assertEqual(engine.ws._sampling["top_k"], 32)
                self.assertEqual(engine.seed, 10)
            async with channel.output_lock(engine):
                self.assertIs(engine.ws, socket)
                self.assertEqual(engine.http.sampling["temperature"], .84)
                self.assertEqual(engine.ws._sampling["top_k"], 51)
                self.assertEqual(engine.seed, 11)
            async with desktop.output_lock(engine):
                self.assertEqual(engine.http.sampling["temperature"], .79)
                self.assertEqual(engine.ws._sampling["top_p"], 1)
                self.assertEqual(engine.ws._sampling["cfg_scale"], 1)
                self.assertIs(engine, await desktop.get("tts", dict(name="breeze", options=alternate)))
                self.assertEqual(engine.reference, ("one", "A"))
            async with desktop.output_lock(engine):
                self.assertEqual(engine.reference, ("two", "B"))
                self.assertIsNot(engine.ws, socket)
                self.assertTrue(socket._closed)
            await desktop.unload("tts")
            stop.assert_not_called()
            async with channel.output_lock(engine):
                self.assertEqual(engine.reference, ("one", "A"))
                self.assertEqual(engine.seed, 11)
            await channel.close()
            factory.assert_called_once()
            start.assert_called_once()
            stop.assert_called_once()
