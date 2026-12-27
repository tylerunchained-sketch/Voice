"""Use one command surface from the stock installation to a verified selection and back."""
import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from PySide6.QtCore import QSettings

from voice import configuration
from voice.config_store import revision
from voice.model_catalog import RECIPES
from voice.model_discovery import discover
from voice.onnx_models import checked_file
from voice.settings_cli import _parser, execute


class OnboardingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "模型 (测试)"
        self.root.mkdir()
        self.settings = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
        self.settings.setFallbacksEnabled(False)
        self.parser = _parser()

    def call(self, *args):
        return execute(self.settings, self.parser.parse_args(list(map(str, args))))

    def create(self, name, contents=b"fixture"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
        return path

    def test_catalog_dry_run_and_existing_file_never_download_or_switch(self):
        initial = revision(self.settings)
        with patch("voice.model_source.build_opener") as downloader, patch("voice.onboarding.isolated") as run:
            catalog = self.call("catalog")
            self.assertTrue({"melo-zh-en", "qwen3-asr", "zipformer-en", "piper-en"} <= catalog["recipes"].keys())
            self.assertIn("tts.breeze", catalog["engines"])
            parent = self.root / "模型目录"
            for name, entry in catalog["recipes"].items():
                self.assertGreater(entry["installed_bytes"], 0)
                self.assertEqual(entry["download_bytes"], sum(item["size"] for item in entry["assets"]))
                planned = self.call("setup", name, "--download", "--models-dir", parent, "--dry-run")
                self.assertEqual(planned["source"], "download")
                self.assertFalse(planned["saved"])
            self.assertFalse(parent.exists())
            self.create(f"模型目录/{RECIPES['qwen3-asr'].bundle.directory}/existing")
            with self.assertRaisesRegex(ValueError, "未覆盖"):
                self.call("setup", "qwen3-asr", "--download", "--models-dir", parent)
            with self.assertRaisesRegex(ValueError, "大小不符"):
                self.call("setup", "melo-zh-en", "--archive", self.create("bad.zip"), "--models-dir", parent)
            self.assertEqual(revision(self.settings), initial)
            downloader.assert_not_called()
            run.assert_not_called()

    def test_detect_existing_models_and_refuse_to_guess_between_weights(self):
        self.create("runtime/example/breeze-server.exe")
        self.create("models/breeze-model-a.gguf")
        self.create("models/breeze-model-b.gguf")
        self.create("voice.wav")
        self.create("llama-cpp/llama-server.exe")
        self.create("models/Qwen-Omni.gguf")
        self.create("models/mmproj-Qwen-Omni.gguf")
        self.create("models/qwen/qwen3_asr_encoder_frontend.onnx")
        self.create("models/qwen/qwen3_asr_encoder_backend.onnx")
        self.create("models/qwen/qwen3_asr_llm.gguf")
        matches = {m["group"]: m for m in self.call("detect", self.root)["candidates"]}
        self.assertEqual(set(matches), {"tts.breeze", "asr.omni_30b", "asr.qwen3_asr"})
        self.assertNotIn("ref_audio", matches["tts.breeze"]["options"])
        self.assertEqual(len(matches["tts.breeze"]["choices"]["model"]), 2)
        self.assertNotIn("mmproj", matches["asr.omni_30b"]["options"]["model"])
        self.assertEqual(matches["asr.qwen3_asr"]["options"]["backend"], "gguf")
        with self.assertRaisesRegex(ValueError, "多个候选"):
            self.call("setup", "tts", "--from", self.root, "--dry-run")
        with self.assertRaisesRegex(ValueError, "唯一"):
            self.call("setup", "asr", "--from", self.root, "--dry-run")
        result = self.call("setup", "tts", "--from", self.root, "--option",
                           f"model={self.root / 'models/breeze-model-a.gguf'}", "--dry-run")
        self.assertEqual(result["missing"], ["ref_audio", "ref_text"])

    def test_new_model_does_not_retain_old_engine_files(self):
        self.call("set", "asr.qwen3_asr", "model=previous", "provider=DML", "backend=gguf",
                  "gguf_python=old.exe", "frontend=stale", "vocabulary=Voice", "threads=3")
        for part in ("conv_frontend.onnx", "encoder.onnx", "decoder.onnx", "tokenizer/vocab.json",
                     "tokenizer/merges.txt", "tokenizer/tokenizer_config.json"):
            self.create(part)
        with patch("voice.onboarding.isolated", new=AsyncMock(return_value={"characters": 4})) as probe:
            saved = self.call("setup", "auto", "--from", self.root, "--keep-selection")
        self.assertTrue(saved["saved"])
        self.assertEqual(self.call("list")["selected"]["asr"], "")
        options = configuration.values(self.settings, "asr.qwen3_asr")
        self.assertEqual(probe.call_args.args[0]["spec"]["options"], options)
        self.assertEqual(options["vocabulary"], "Voice")
        self.assertEqual(options["threads"], 3)
        self.assertEqual(options["provider"], "cpu")
        self.assertFalse(options["gguf_python"])
        self.assertEqual(options["backend"], "onnx")
        self.assertNotIn("stale", options["frontend"])
        self.call("undo", saved["undo_id"])
        self.assertEqual(configuration.values(self.settings, "asr.qwen3_asr")["frontend"], "stale")

    def test_new_gguf_weights_reuse_the_matching_helper_and_device(self):
        self.call("set", "asr.qwen3_asr", "model=previous", "provider=DML", "backend=gguf",
                  "gguf_python=dedicated.exe", "frontend=stale", "vocabulary=Voice")
        for part in ("qwen3_asr_encoder_frontend.onnx", "qwen3_asr_encoder_backend.onnx", "qwen3_asr_llm.gguf"):
            self.create(part)
        with patch("voice.onboarding.isolated", new=AsyncMock(return_value={"characters": 5})):
            self.call("setup", "auto", "--from", self.root)
        options = configuration.values(self.settings, "asr.qwen3_asr")
        self.assertEqual(options["provider"], "DML")
        self.assertEqual(options["gguf_python"], "dedicated.exe")
        self.assertEqual(options["frontend"], str(self.root / "qwen3_asr_encoder_frontend.onnx"))

    def test_vits_with_espeak_data_does_not_require_a_second_dictionary(self):
        for part in ("model.onnx", "tokens.txt", "espeak-ng-data/phondata"):
            self.create(part)
        detected, = self.call("detect", self.root)["candidates"]
        self.assertFalse(detected["missing"])
        self.assertEqual(detected["options"]["data_dir"], str(self.root / "espeak-ng-data"))
        result = self.call("setup", "auto", "--from", self.root, "--dry-run")
        self.assertEqual(result["group"], "tts.vits")

    def test_pointer_files_are_not_models(self):
        pointer = self.create("model.int8.onnx", b"version https://git-lfs.github.com/spec/v1\noid sha256:dummy")
        with self.assertRaisesRegex(ValueError, "指针"):
            checked_file(pointer)
        self.create("tokens.txt")
        self.create("lexicon.txt")
        real = self.create("model.onnx")
        match, = discover(self.root)
        self.assertEqual(match["options"]["weights"], str(real))
        self.assertFalse(match["choices"])

    def test_failed_probe_invalid_option_and_verify_only_keep_user_selection(self):
        first = self.call("set", "desktop", "volume=87")["revision"]
        with self.assertRaisesRegex(ValueError, "缺少|目录"):
            self.call("setup", "tts.vits", "--from", self.root)
        with patch("voice.onboarding.isolated", new=AsyncMock(return_value={"samples": 12})) as probe:
            with self.assertRaisesRegex(ValueError, "范围"):
                self.call("setup", "tts.breeze", "--option", "top_p=1.5")
            probe.assert_not_called()
            options = {"ref_audio": str(self.root / "voice.wav"), "ref_text": "不在输出中回显", "external": True}
            path = self.create("options.json", json.dumps(options).encode())
            result = self.call("setup", "tts.breeze", "--options", path, "--verify-only")
            self.assertFalse(result["saved"])
            self.assertNotIn("不在输出中回显", json.dumps(result, ensure_ascii=False))
        self.assertEqual(self.call("list")["revision"], first)
        self.assertEqual(self.call("list")["selected"]["tts"], "windows")
        self.assertGreater(self.call("verify", "tts")["verification"]["samples"], 0)

    def test_breeze_verification_uses_selected_pair_and_sample_language(self):
        plan = self.call("setup", "tts.breeze", "--option", "ref_language=en", "--dry-run")
        self.assertEqual(plan["missing"], ["ref_audio_en", "ref_text_en"])
        self.call("set", "tts.breeze", "ref_language=en", "ref_audio_en=voice.wav", "ref_text_en=Hello.")
        with patch("voice.onboarding.isolated", new=AsyncMock(return_value={"samples": 12})) as probe:
            self.call("verify", "tts.breeze")
            self.assertEqual(probe.await_args.args[0]["language"], "en")
            self.call("verify", "tts.breeze", "--language", "zh")
            self.assertEqual(probe.await_args.args[0]["language"], "zh")

    def test_user_edit_during_probe_wins_without_losing_either_settings_group(self):
        async def probe(*args, **kwargs):
            self.call("set", "desktop", "volume=61")
            return {"samples": 123}

        with patch("voice.onboarding.isolated", new=probe), self.assertRaisesRegex(ValueError, "变化"):
            self.call("setup", "tts.windows", "--option", "voice=")
        self.assertEqual(self.call("get", "desktop", "volume")["values"]["volume"], 61)
        self.assertFalse(configuration.values(self.settings, "tts.windows"))

    def test_plugins_with_directory_models_use_the_same_setup_flow(self):
        schema = [dict(key="model", type="directory"), dict(key="language", type="string")]
        with patch("voice.plugins.names", return_value=["fixture"]), \
                patch("voice.settings_cli._inspect", return_value={"fields": schema}), \
                patch("voice.onboarding.isolated", new=AsyncMock(return_value={"samples": 10})) as check:
            result = self.call("setup", "tts.fixture", "--from", self.root, "--option", "language=zh")
            self.assertTrue(result["saved"])
            self.assertEqual(check.call_args.args[0]["spec"]["options"], dict(model=str(self.root), language="zh"))
            self.assertEqual(configuration.values(self.settings, "engines")["tts"], "fixture")
            self.call("undo", result["undo_id"])
        self.assertEqual(self.call("list")["selected"]["tts"], "windows")

    @unittest.skipUnless(os.environ.get("VOICE_TEST_DEMO_MODELS"), "set VOICE_TEST_DEMO_MODELS")
    def test_two_real_english_archives_from_clean_settings(self):
        models = Path(os.environ["VOICE_TEST_DEMO_MODELS"])
        for recipe in ("piper-en", "zipformer-en"):
            bundle = RECIPES[recipe].bundle
            path = models / (bundle.directory + ".tar.bz2")
            if not path.is_file():
                self.skipTest("set VOICE_TEST_DEMO_MODELS with both source archives")
            lexicon = ("--lexicon", models / bundle.directory / "lexicon.txt") if bundle.lexicon else ()
            report = self.call("setup", recipe, "--archive", path, "--models-dir", self.root, *lexicon)
            self.assertTrue(report["saved"])
            if lexicon:
                self.assertGreater(report["verification"]["peak"], 0.)
            else:
                self.assertIn("FOX", report["verification"]["transcript"].upper())
            with patch("voice.model_source.build_opener") as network:
                reuse = self.call("setup", recipe, "--download", "--models-dir", self.root, "--dry-run")
                self.assertEqual(reuse["source"], "installed")
                network.assert_not_called()

    @unittest.skipUnless(os.environ.get("VOICE_TEST_MELO_ARCHIVE"), "set VOICE_TEST_MELO_ARCHIVE")
    def test_melo_archive_and_undo_from_clean_settings(self):
        report = self.call("setup", "melo-zh-en", "--archive", os.environ["VOICE_TEST_MELO_ARCHIVE"],
                           "--models-dir", self.root)
        self.assertGreater(report["verification"]["samples"], 0)
        directory = Path(report["directory"])
        self.assertTrue((directory / "LICENSE").exists())
        self.assertFalse((directory / "model.int8.onnx").exists())
        self.call("undo", report["undo_id"])
        self.assertTrue(directory.is_dir())
        self.assertEqual(self.call("list")["selected"]["tts"], "windows")


class ProbeIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_probe_in_worker_never_launches_an_unloaded_engine(self):
        from voice.runtime import Runtime

        events = []
        runtime = Runtime(events.append)
        self.addAsyncCleanup(runtime.close)
        with patch("voice.plugins.load") as launch:
            await runtime.receive(dict(id=5, action="probe", check=dict(kind="tts", spec={"name": "breeze"})))
            await asyncio.wait_for(runtime._probes[5], 2)
            launch.assert_not_called()
            self.assertEqual(events, [dict(id=5, event="done", probe=None)])
            self.assertFalse(runtime.bank._active)

    async def test_a_silent_engine_is_not_a_successful_setup(self):
        from types import SimpleNamespace
        from voice.audio import wav_bytes
        from voice.probe import run

        with patch("voice.plugins.load", return_value=SimpleNamespace(synthesize=lambda *a, **k: wav_bytes(bytes(3200)))):
            with self.assertRaisesRegex(ValueError, "有效语音"):
                await run(dict(kind="tts", spec={"name": "demo"}))
