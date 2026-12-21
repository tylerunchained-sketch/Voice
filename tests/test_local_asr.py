import asyncio
import base64
import io
import json
import unittest
from unittest.mock import AsyncMock, patch
import wave

import httpx
import numpy as np
from websockets.asyncio.server import serve

from voice import local_asr as ear_manager
from voice.asr_chunks import RATE
from voice.local_asr import EarUnavailable, OmniOutputTooLong, LocalRecognizer


def wav_frames(wav):
    with wave.open(io.BytesIO(wav), "rb") as audio:
        return audio.getnframes()


def omni_response(text="", *, finish_reason="stop"):
    return httpx.Response(200, json={"choices": [{
        "finish_reason": finish_reason,
        "message": {"content": json.dumps({"segments": [{"cue": "", "text": text}]})},
    }]})


class RecognizerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ear = LocalRecognizer()
        self.addAsyncCleanup(self.ear.close)

    async def test_omni_prompt_is_unchanged_without_context(self):
        requests = []

        def respond(req):
            requests.append(json.loads(req.content)["messages"][1]["content"][1]["text"])
            return omni_response("heard")

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            for context in ("", "[轻声] Prior technical term"):
                result = await ear_manager.transcribe_omni(b"wav", client=client, prev_text=context)
                self.assertEqual(result, [("", "heard")])
        self.assertEqual(requests[0], ear_manager.ASR_REQUEST)
        self.assertTrue(requests[1].startswith(ear_manager.ASR_REQUEST + "\n"))
        self.assertIn('前段参考："Prior technical term"', requests[1])
        self.assertNotIn("[轻声]", requests[1])

    async def test_context_echo_retries_once_and_keeps_genuine_repetition(self):
        reference = "Earlier opening words, followed by a unique ending phrase."
        cases = (
            ("[轻声] " + reference, reference[:len(reference) * 3 // 4] + " more", "New words"),
            ("  " + reference, "unique ending phrase. More words", "unique ending phrase. More words"),
            ("ABCDEFGHIJKLMNOP", "abcdefghijkl genuinely spoken", "Only the spoken text"),
        )
        for context, echo, result in cases:
            with self.subTest(context=context, echo=echo):
                with patch.object(self.ear, "_omni_request", new=AsyncMock(side_effect=[
                    [("轻声", echo)], [("", result)],
                ])) as request:
                    pcm = np.full(RATE, 0.5, dtype="<f4").tobytes()
                    token = self.ear.asr_engine_token()
                    self.assertEqual(await self.ear._decode_omni_chunk(pcm, context, token), [("", result)])
                    self.assertEqual([call.args[1:] for call in request.await_args_list],
                                     [(context, token), ("", token)])
                    self.assertEqual(request.await_args_list[0].args[0], request.await_args_list[1].args[0])

    async def test_output_length_resplits_at_quiet_midpoint_on_same_engine(self):
        pcm = np.full(12 * RATE, 0.5, dtype="<f4")
        pcm[64 * RATE // 10:67 * RATE // 10] = 0
        split = 65 * RATE // 10
        for right_fails in (False, True):
            with self.subTest(right_fails=right_fails):
                prompts = []

                def respond(req):
                    self.assertEqual(req.url.port, ear_manager.OMNI_PORT)
                    content = json.loads(req.content)["messages"][1]["content"]
                    clip = base64.b64decode(content[0]["input_audio"]["data"])
                    prompts.append((wav_frames(clip), content[1]["text"]))
                    if len(prompts) == 1:
                        return omni_response(finish_reason="length")
                    if len(prompts) == 2:
                        return omni_response("left spoken words")
                    if right_fails:
                        return httpx.Response(400)
                    return omni_response("right spoken words")

                with patch("voice.local_asr.transcribe_caps", new_callable=AsyncMock) as caps:
                    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                        with patch.object(self.ear, "_http", client):
                            if right_fails:
                                with self.assertRaises(EarUnavailable) as raised:
                                    await self.ear.transcribe_omni_chunk(pcm.tobytes())
                                self.assertNotIsInstance(raised.exception, OmniOutputTooLong)
                                self.assertEqual(raised.exception.partial_segments, [("", "left spoken words")])
                            else:
                                result = await self.ear.transcribe_omni_chunk(pcm.tobytes())
                                self.assertEqual(result, [("", "left spoken words"), ("", "right spoken words")])
                    caps.assert_not_awaited()
                self.assertEqual([samples for samples, _ in prompts], [len(pcm), split, len(pcm) - split])
                self.assertIn('前段参考："left spoken words"', prompts[-1][1])

    async def test_capswriter_binary_subprotocol_and_partial_results(self):
        received = []

        async def server(ws):
            request = json.loads(await ws.recv())
            received.append((ws.subprotocol, request))
            for task, text, final in [("old", "stale", True), (request["task_id"], "incomplete", False),
                                      (request["task_id"], "heard", True)]:
                await ws.send(json.dumps({"task_id": task, "is_final": final, "text": text}))

        async with serve(server, "127.0.0.1", 0, subprotocols=["binary"]) as listener:
            engine = LocalRecognizer("capswriter")
            engine.configure({"port": listener.sockets[0].getsockname()[1], "vocabulary": "example",
                              "language": "en"})
            self.addAsyncCleanup(engine.close)
            pcm = np.array([0, 100, -300, 1024, 32767], dtype="<i2")
            self.assertEqual(await engine.transcribe_chunk(pcm.tobytes(), ""), [("", "heard")])
        proto, message = received[0]
        self.assertEqual((proto, message["source"], message["language"], message["context"]),
                         ("binary", "mic", "en", "example"))
        np.testing.assert_array_equal(np.frombuffer(base64.b64decode(message["data"]), "<f4"),
                                      pcm.astype(np.float32) / 32768)

    async def test_omni_serializes_active_requests_and_ignores_late_results(self):
        started = asyncio.Event()
        release = asyncio.Event()
        count = peak = 0

        async def decode(*args, **kwargs):
            nonlocal count, peak
            count += 1
            peak = max(peak, count)
            started.set()
            await release.wait()
            count -= 1
            return [("", "heard")]

        with patch.object(ear_manager, "transcribe_omni", side_effect=decode):
            jobs = [asyncio.create_task(self.ear.transcribe_chunk(bytes(320), "")) for _ in range(3)]
            await asyncio.wait_for(started.wait(), 2)
            release.set()
            self.assertEqual(await asyncio.gather(*jobs), [[("", "heard")]] * 3)
            self.assertEqual(peak, 1)
            release.clear()
            started.clear()
            job = asyncio.create_task(self.ear.transcribe_chunk(bytes(640), ""))
            await asyncio.wait_for(started.wait(), 2)
            await self.ear.close()
            release.set()
            with self.assertRaisesRegex(EarUnavailable, "切换"):
                await job

    async def test_missing_service_paths_never_start_a_process(self):
        self.ear.configure({"executable": "nonexistent-example.exe"})
        with patch.object(ear_manager, "WindowsJob") as job:
            with self.assertRaises(FileNotFoundError):
                await self.ear.start()
            job.assert_not_called()
