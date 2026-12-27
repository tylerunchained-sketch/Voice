"""Isolated recognizer protocol, using a replacement engine and temporary model files."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import numpy as np

from voice import qwen_hybrid
from voice.audio import wav_bytes
from voice.engines import Engines
from voice.local_asr import ASR_PROMPT, transcribe_omni
from voice.qwen_asr import QwenRecognizer


class HybridTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "本机 模型"
        self.root.mkdir()
        for f in ("qwen3_asr_encoder_frontend.onnx", "qwen3_asr_encoder_backend.onnx", "qwen3_asr_llm.gguf"):
            (self.root / f).touch()
        self.options = dict(model=str(self.root), provider="DML", backend="gguf",
                            gguf_python=sys.executable, gpu=True, dml_pad_to=30, n_ctx=2048,
                            memory_num=1, chunk_size=80.0, temperature=0.4, vocabulary="Voice")
        self.spec = dict(name="qwen3_asr", options=self.options)
        self.host = Engines()
        self.addAsyncCleanup(self.host.close)

    def test_model_variants_and_short_audio_keep_actual_duration(self):
        config = qwen_hybrid.configuration(self.options)
        self.assertEqual(config["dml_pad_to"], 30)
        self.assertTrue(config["llm_use_gpu"])
        self.assertEqual(config["onnx_provider"], "DML")
        self.assertTrue(config["llm_fn"].endswith("qwen3_asr_llm.gguf"))
        (self.root / "qwen3_asr_llm.q4_k.gguf").touch()
        self.assertTrue(qwen_hybrid.configuration(self.options)["llm_fn"].endswith("qwen3_asr_llm.q4_k.gguf"))
        engine = SimpleNamespace(asr=Mock(return_value=SimpleNamespace(text="language Chinese<asr_text>测试")))
        for count in (791, 16000, 106623, 16000 * 80):
            samples = np.zeros(count, dtype=np.float32)
            self.assertEqual(qwen_hybrid.recognize(engine, samples, self.options), "测试")
            kwargs = engine.asr.call_args.kwargs
            self.assertEqual(int(kwargs["chunk_size_sec"] * 16000), count)
            self.assertEqual(kwargs["temperature"], 0.4)
            self.assertEqual(kwargs["context"], "Voice")
        self.assertEqual(qwen_hybrid.recognize(engine, [], self.options), "")

    async def test_missing_files_never_start_an_external_program(self):
        with patch("voice.agents.pipe_process") as launch:
            for key in ("decoder", "gguf_python", "model", "encoder", "frontend"):
                with self.subTest(key=key), self.assertRaises((FileNotFoundError, ValueError)):
                    await self.host.get("asr", dict(self.spec, options={**self.options, key: str(self.root / "absent")}))
            launch.assert_not_called()

    def test_blank_paths_numbers_and_prebound_cleanup(self):
        decoder = QwenRecognizer()
        close = decoder.close
        decoder.configure(dict(self.options, gguf_python="   ", encoder=" ", model=" " + str(self.root) + " "))
        config = qwen_hybrid.configuration(decoder.engine.options)
        self.assertEqual(config["model_dir"], str(self.root))
        engine = decoder.engine.model = Mock()
        decoder.engine.gguf = True
        close()
        engine.shutdown.assert_called_once()
        with self.assertRaises(ValueError):
            qwen_hybrid.configuration({"model": "   "})
        for key, value in (("chunk_size", 0), ("memory_num", -1), ("dml_pad_to", True), ("temperature", None),
                           ("gguf_timeout", -1), ("gguf_timeout", True), ("gguf_timeout", 1.5)):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                qwen_hybrid.configuration({**self.options, key: value})

    async def test_isolated_timeout_settings_and_startup_timeout(self):
        decoder = QwenRecognizer()
        decoder.configure(self.options)
        engine = decoder.engine
        self.assertEqual(engine._timeout(bytes(32000)), 90)
        self.assertEqual(engine._timeout(bytes(320000)), 100)
        engine.options["gguf_timeout"] = 144
        self.assertEqual(engine._timeout(bytes(320000)), 144)
        with patch("voice.agents.pipe_process", side_effect=TimeoutError):
            with self.assertRaisesRegex(RuntimeError, "启动超时"):
                await engine.start()
        self.assertIsNone(engine.child)

    async def test_timeout_after_process_creation_releases_child(self):
        helper = self.root / "delayed.py"
        helper.write_text("import time\ntime.sleep(60)\n", encoding="ascii")
        decoder = QwenRecognizer()
        decoder.configure(self.options)
        engine = decoder.engine
        slow_timeout = asyncio.timeout
        with patch.object(qwen_hybrid, "__file__", str(helper)), \
                patch("voice.qwen_asr.asyncio.timeout", side_effect=lambda _: slow_timeout(.5)):
            task = asyncio.create_task(engine.start())
            async with slow_timeout(2):
                while engine.child is None and not task.done():
                    await asyncio.sleep(.002)
            child = engine.child
            with self.assertRaisesRegex(RuntimeError, "启动超时"):
                await task
        self.assertIsNotNone(child)
        self.assertIsNotNone(child.returncode)
        self.assertIsNone(engine.child)

    async def test_child_reuse_cancel_restart_and_unload(self):
        # The real helper runs from a different Python environment. Only the SDK is a fixture here.
        source = Path(qwen_hybrid.__file__).read_text(encoding="utf-8")
        sdk = '''
import time
import types
class Fixture:
    def asr(self, **values):
        print("library progress on stdout", flush=True)
        if len(values["audio"]) == 123:
            time.sleep(60)
        return types.SimpleNamespace(text="接收" + str(len(values["audio"])))
    def shutdown(self):
        pass

def load(config):
    assert config["llm_use_gpu"] and config["dml_pad_to"] == 30
    assert not os.environ.get("VOICE_CHAT_API_KEY") and not os.environ.get("VOICE_DISCORD_TOKEN")
    return Fixture()
'''
        fixture = self.root / "worker.py"
        trigger = 'if __name__ == "__main__":'
        fixture.write_text(source.replace(trigger, sdk + "\n" + trigger), encoding="utf-8")
        self.enterContext(patch.object(qwen_hybrid, "__file__", str(fixture)))
        self.enterContext(patch.dict(os.environ, VOICE_CHAT_API_KEY="fixture", VOICE_DISCORD_TOKEN="fixture"))
        async with asyncio.timeout(15):
            decoder = await self.host.get("asr", self.spec)
            self.assertIsInstance(decoder, QwenRecognizer)
            child = decoder.engine.child
            self.assertIsNotNone(child)
            self.assertTrue(decoder.is_running())
            self.assertIs(decoder.model, child)
            self.assertTrue(decoder.gguf)
            self.assertEqual(decoder.options["backend"], "gguf")
            self.assertEqual(await self.host.decode(decoder, bytes(8000)), [("", "接收4000")])
            self.assertEqual(await self.host.decode_wav(decoder, wav_bytes(bytes(32000))), "接收16000")
            self.assertIs((await self.host.get("asr", self.spec)).engine.child, child)
            delayed = asyncio.create_task(self.host.decode(decoder, bytes(246)))
            await asyncio.sleep(0.05)
            self.assertFalse(delayed.done())
            delayed.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await delayed
            self.assertIsNotNone(child.returncode)
            self.assertFalse(decoder.is_running())
            self.assertEqual(await self.host.decode(decoder, bytes(8000)), [("", "接收4000")])
            self.assertTrue(decoder.is_running())
            replacement = decoder.engine.child
            self.assertNotEqual(child.pid, replacement.pid)
            with patch.object(decoder.engine, "_timeout", return_value=0.05):
                with self.assertRaisesRegex(RuntimeError, "超时"):
                    await self.host.decode(decoder, bytes(246))
            self.assertIsNotNone(replacement.returncode)
            self.assertEqual(await self.host.decode(decoder, bytes(3200)), [("", "接收1600")])
            replacement = decoder.engine.child
            await self.host.unload("asr")
            self.assertIsNotNone(replacement.returncode)
            self.assertIsNone(decoder.engine.child)

    async def test_custom_omni_instructions_and_vocabulary_stay_local_to_selected_model(self):
        prompts = []

        def receive(request):
            body = json.loads(request.content)
            prompts.append(body["messages"][0]["content"])
            return httpx.Response(200, json={"choices": [{"message": {"content": '{"segments":[]}'}}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
            await transcribe_omni(b"fixture", client=client, instructions="custom prompt", vocabulary="Voice")
            await transcribe_omni(b"fixture", client=client)
            await transcribe_omni(b"fixture", client=client, instructions="  \n")
        self.assertEqual(prompts, ["custom prompt\n术语参考：Voice", ASR_PROMPT, ASR_PROMPT])
