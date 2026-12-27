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
        self.enterContext(patch("voice.onboarding.library", return_value=self.root / "Voice Models"))

    def call(self, *args):
        return execute(self.settings, self.parser.parse_args(list(map(str, args))))

    def create(self, name, contents=b"fixture"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
        return path

    def test_read_only_guide_resolves_both_model_names_and_returns_runnable_argv(self):
        initial = revision(self.settings)
        with patch("voice.model_source.build_opener") as download, patch("voice.onboarding.isolated") as run, \
                patch("voice.plugins.load") as load, patch("voice.settings_cli._inspect") as inspect:
            result = self.call("guide", "--asr", "Qwen3-ASR 0.6B", "--tts", "MeloTTS")
            self.assertEqual(result["guide_version"], 1)
            self.assertEqual(result["revision"], initial)
            self.assertFalse(result["saved"])
            self.assertFalse(result["selected"]["tts"])
            self.assertIsNone(result["tts_skill"]["current"])
            self.assertEqual(result["tts_skill"]["after_setup"], ["tts-skill", "vits"])
            for kind, slug in (("asr", "qwen3-asr"), ("tts", "melo-zh-en")):
                plan = result["plans"][kind]
                self.assertEqual(plan["status"], "planned")
                self.assertEqual(plan["setup"], ["setup", slug, "--download"])
                self.assertEqual(plan["verify"], ["verify", RECIPES[slug].group])
                self.assertEqual(plan["download_bytes"], RECIPES[slug].describe()["download_bytes"])
            download.assert_not_called()
            run.assert_not_called()
            load.assert_not_called()
            inspect.assert_not_called()
        for plan in result["plans"].values():
            dry = self.call(*plan["dry_run"])
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["group"], plan["group"])
        self.assertFalse((self.root / "Voice Models").exists())
        self.assertEqual(revision(self.settings), initial)

    def test_expression_queries_are_optional_read_only_and_target_the_entry_point(self):
        fresh = self.call("guide")["tts_skill"]
        self.assertIsNone(fresh["current"])
        self.assertEqual(fresh["after_setup"], ["tts-skill"])
        self.settings.setValue("tts", "windows")
        initial = revision(self.settings)
        with patch("voice.plugins.load") as load, patch("voice.settings_cli._inspect") as inspect:
            self.assertNotIn("tts_skill", self.call("guide", "--asr", "Qwen3-ASR"))
            self.assertIsNone(self.call("guide", "--tts", "unknown")["tts_skill"]["after_setup"])
            self.assertEqual(self.call("guide")["tts_skill"]["current"], ["tts-skill"])
            commands = self.call("guide", "--tts", "Breeze")["tts_skill"]
            load.assert_not_called()
            inspect.assert_not_called()
        self.assertEqual(self.call(*commands["current"])["entry_point"], "windows")
        self.assertEqual(self.call(*commands["after_setup"])["entry_point"], "breeze")
        self.assertEqual(revision(self.settings), initial)

    def test_matching_never_substitutes_another_version_kind_or_plugin(self):
        self.assertFalse(self.call("guide")["plans"])
        result = self.call("guide", "--asr", "Qwen3-ASR-1.7B", "--tts", "Qwen3-ASR")["plans"]
        self.assertEqual(result["asr"]["status"], "needs_input")
        self.assertEqual(result["asr"]["group"], "asr.qwen3_asr")
        self.assertEqual(self.call(*result["asr"]["dry_run"])["missing"], ["model"])
        self.assertEqual(result["tts"]["status"], "unknown")
        self.assertEqual(result["tts"]["entry_point"], "voice.v1.tts")
        self.assertNotIn("setup", result["asr"])
        self.assertNotIn("install", result["tts"])
        self.assertNotIn("setup", self.call("guide", "--asr", "Qwen3-ASR-9.9B")["plans"]["asr"])
        names = {kind: list(group) for kind, group in configuration.plugins.BUILTINS.items()}
        names["tts"].extend(["melo_tts", "custom-voice"])
        names["extension"] = []
        standalone = {"filename": "companion.voiceaddon", "sha256": "a" * 64}
        registry = dict(available=names, portable=True, bundled=["ming-tiny"], standalone=dict(companion=standalone))
        with patch("voice.addons.plugin_status", return_value=registry), \
                patch("voice.plugins.names", side_effect=names.__getitem__), patch("voice.plugins.load") as load:
            result = self.call("guide", "--tts", "Ming-3.0-tts-tiny")
            self.assertEqual(result["companion"]["filename"], standalone["filename"])
            self.assertEqual(result["companion"]["install"], ["plugins", "install", standalone["filename"], "--offline"])
            self.assertFalse(result["companion"]["installed"])
            self.assertFalse(result["companion"]["registration_pending"])
            self.assertTrue(result["companion"]["restart_after_install"])
            self.assertEqual(result["plans"]["tts"]["install"], ["plugins", "install", "ming-tiny"])
            self.assertEqual(result["tts_skill"]["after_setup"], ["tts-skill", "ming-tiny"])
            match = self.call("guide", "--tts", "MeloTTS")["plans"]["tts"]
            self.assertEqual(match["status"], "ambiguous")
            self.assertCountEqual(match["candidates"], ["melo-zh-en", "tts.melo_tts"])
            explicit = self.call("guide", "--tts", "tts.custom-voice")["plans"]["tts"]
            self.assertEqual(explicit["schema"], ["schema", "tts.custom-voice"])
            self.assertEqual(self.call("guide", "--tts", "tts.custom-voice")["tts_skill"]["after_setup"],
                             ["tts-skill", "custom-voice"])
            load.assert_not_called()

    def test_guide_distinguishes_an_installed_companion_from_an_older_open_panel(self):
        from voice.addons import plugin_status
        registry = plugin_status()
        listed = self.call("list")
        for installed, visible in ((True, False), (True, True), (False, True), (False, False)):
            registry["available"]["extension"] = ["companion"] if installed else []
            groups = [g for g in listed["groups"] if g != "extension.companion"]
            if visible:
                groups.append("extension.companion")
            with self.subTest(installed=installed, visible=visible), \
                    patch("voice.addons.plugin_status", return_value=registry), \
                    patch("voice.onboarding.transact", return_value={**listed, "groups": groups}):
                result = self.call("guide")["companion"]
                self.assertIs(result["installed"], installed)
                self.assertIs(result["registration_pending"], installed != visible)

    def test_guide_can_set_up_asr_alone_then_tts_and_undo_independently(self):
        for part in ("encoder.onnx", "decoder.onnx", "joiner.onnx", "tokens.txt"):
            self.create(f"听写 模型/{part}")
        for part in ("model.onnx", "tokens.txt", "lexicon.txt"):
            self.create(f"朗读 模型/{part}")
        plans = self.call("guide", "--asr-dir", self.root, "--tts-dir", self.root)["plans"]
        self.assertEqual(plans["asr"]["group"], "asr.transducer")
        self.assertEqual(plans["tts"]["group"], "tts.vits")
        asr = self.call("guide", "--asr", "Zipformer", "--asr-dir", self.root)["plans"]
        self.assertEqual(list(asr), ["asr"])
        self.assertEqual(asr["asr"]["setup"], plans["asr"]["setup"])
        with patch("voice.onboarding.isolated", new=AsyncMock(return_value=dict(engine="asr.transducer", characters=3))) as run:
            saved = self.call(*plans["asr"]["setup"])
            self.assertEqual(run.await_args.args[0]["kind"], "asr")
            self.assertEqual(self.call("list")["selected"]["asr"], "transducer")
            self.assertFalse(self.call("list")["selected"]["tts"])
            run.side_effect = ValueError("合成失败")
            with self.assertRaisesRegex(ValueError, "合成失败"):
                self.call(*plans["tts"]["setup"])
            self.assertEqual(self.call("list")["revision"], saved["revision"])
            run.side_effect = None
            run.return_value = dict(engine="tts.vits", samples=500)
            tts = self.call(*plans["tts"]["setup"])
            self.assertEqual(self.call("list")["selected"]["tts"], "vits")
        self.call("undo", tts["undo_id"])
        self.assertFalse(self.call("list")["selected"]["tts"])
        self.assertEqual(self.call("list")["selected"]["asr"], "transducer")
        self.call("undo", saved["undo_id"])
        self.assertFalse(self.call("list")["selected"]["asr"])

    def test_explicit_local_directory_never_falls_back_to_download_or_guesses_between_files(self):
        result = self.call("guide", "--asr", "Qwen3-ASR", "--asr-dir", self.root / "missing",
                           "--tts", "MeloTTS")["plans"]
        self.assertEqual(result["asr"]["status"], "needs_input")
        self.assertNotIn("setup", result["asr"])
        self.assertEqual(result["tts"]["recipe"], "melo-zh-en")
        self.create("voices/model.onnx")
        self.create("voices/tokens.txt")
        row = self.call("guide", "--tts-dir", self.root)["plans"]["tts"]
        self.assertEqual(row["missing"], ["lexicon"])
        self.assertNotIn("setup", row)
        self.create("voices/lexicon.txt")
        self.create("voices/alternate.onnx")
        row = self.call("guide", "--tts-dir", self.root)["plans"]["tts"]
        self.assertEqual(len(row["choices"]["weights"]), 2)
        self.assertNotIn("setup", row)
        self.create("other/model.onnx")
        self.create("other/tokens.txt")
        self.assertEqual(self.call("guide", "--tts-dir", self.root)["plans"]["tts"]["status"], "ambiguous")

    def test_guide_reuses_the_catalog_and_declines_a_known_different_checkpoint(self):
        with patch("voice.onboarding._installed", return_value=True):
            ready = self.call("guide", "--asr", "Qwen3-ASR")["plans"]["asr"]
            self.assertEqual(ready["setup"], ["setup", "qwen3-asr"])
            self.assertEqual(ready["download_bytes"], 0)
        folder = "Voice Models/" + RECIPES["qwen3-asr"].bundle.directory
        for part in ("conv_frontend.onnx", "encoder.onnx", "decoder.onnx", "tokenizer/vocab.json",
                     "tokenizer/merges.txt", "tokenizer/tokenizer_config.json"):
            self.create(folder + "/" + part)
        for name, flags in (("Qwen3-ASR", ()), ("Qwen3-ASR 1.7B", ("--asr-dir", self.root / folder))):
            row = self.call("guide", "--asr", name, *flags)["plans"]["asr"]
            self.assertEqual(row["status"], "needs_input")
            self.assertNotIn("setup", row)
        for part in ("en_US-lessac-medium.onnx", "en_US-lessac-medium.onnx.json", "tokens.txt", "lexicon.txt"):
            self.create("english/" + part)
        conflict = self.call("guide", "--tts", "MeloTTS", "--tts-dir", self.root / "english")["plans"]["tts"]
        self.assertEqual(conflict["detected"], ["piper-en"])
        self.assertNotIn("setup", conflict)

    def test_missing_empty_and_mismatched_probe_receipts_never_save_a_selection(self):
        before = revision(self.settings)
        for report in (None, {}, dict(engine="asr.capswriter", characters=0),
                       dict(engine="asr.qwen3_asr", characters=3), dict(engine="asr.capswriter", samples=42)):
            with self.subTest(report=report), patch("voice.onboarding.isolated", new=AsyncMock(return_value=report)):
                with self.assertRaisesRegex(ValueError, "有效结果"):
                    self.call("setup", "asr.capswriter")
                self.assertEqual(revision(self.settings), before)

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
        with patch("voice.onboarding.isolated", new=AsyncMock(return_value=dict(engine="asr.qwen3_asr", characters=4))) as probe:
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
        with patch("voice.onboarding.isolated", new=AsyncMock(return_value=dict(engine="asr.qwen3_asr", characters=5))):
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
        with patch("voice.onboarding.isolated", new=AsyncMock(return_value=dict(engine="tts.breeze", samples=12))) as probe:
            with self.assertRaisesRegex(ValueError, "范围"):
                self.call("setup", "tts.breeze", "--option", "top_p=1.5")
            probe.assert_not_called()
            options = {"ref_audio": str(self.root / "voice.wav"), "ref_text": "不在输出中回显", "external": True}
            path = self.create("options.json", json.dumps(options).encode())
            result = self.call("setup", "tts.breeze", "--options", path, "--verify-only")
            self.assertFalse(result["saved"])
            self.assertNotIn("不在输出中回显", json.dumps(result, ensure_ascii=False))
        self.assertEqual(self.call("list")["revision"], first)
        self.assertFalse(self.call("list")["selected"]["tts"])
        with self.assertRaisesRegex(ValueError, "尚未选择"):
            self.call("verify", "tts")
        self.assertGreater(self.call("verify", "tts.windows")["verification"]["samples"], 0)
        self.assertFalse(self.call("list")["selected"]["tts"])

    def test_breeze_verification_uses_selected_pair_and_sample_language(self):
        plan = self.call("setup", "tts.breeze", "--option", "ref_language=en", "--dry-run")
        self.assertEqual(plan["missing"], ["ref_audio_en", "ref_text_en"])
        self.call("set", "tts.breeze", "ref_language=en", "ref_audio_en=voice.wav", "ref_text_en=Hello.")
        with patch("voice.onboarding.isolated", new=AsyncMock(return_value=dict(engine="tts.breeze", samples=12))) as probe:
            self.call("verify", "tts.breeze")
            self.assertEqual(probe.await_args.args[0]["language"], "en")
            self.call("verify", "tts.breeze", "--language", "zh")
            self.assertEqual(probe.await_args.args[0]["language"], "zh")

    def test_user_edit_during_probe_wins_without_losing_either_settings_group(self):
        async def probe(*args, **kwargs):
            self.call("set", "desktop", "volume=61")
            return dict(engine="tts.windows", samples=123)

        with patch("voice.onboarding.isolated", new=probe), self.assertRaisesRegex(ValueError, "变化"):
            self.call("setup", "tts.windows", "--option", "voice=")
        self.assertEqual(self.call("get", "desktop", "volume")["values"]["volume"], 61)
        self.assertFalse(configuration.values(self.settings, "tts.windows"))

    def test_adapter_dry_run_reports_missing_paths_and_multiline_fields(self):
        fields = [dict(key=k, type=k, required=True) for k in ("file", "directory", "text", "string")]
        with patch("voice.plugins.names", return_value=["fixture"]), \
                patch("voice.settings_cli._inspect", return_value={"fields": fields}):
            plan = self.call("setup", "tts.fixture", "--dry-run", "--option", "string=chosen")
            self.assertCountEqual(plan["missing"], ["file", "directory", "text"])
            self.assertFalse(plan["saved"])

    def test_plugins_with_directory_models_use_the_same_setup_flow(self):
        schema = [dict(key="model", type="directory"), dict(key="language", type="string")]
        with patch("voice.plugins.names", return_value=["fixture"]), \
                patch("voice.settings_cli._inspect", return_value={"fields": schema}), \
                patch("voice.onboarding.isolated", new=AsyncMock(return_value=dict(engine="tts.fixture", samples=10))) as check:
            result = self.call("setup", "tts.fixture", "--from", self.root, "--option", "language=zh")
            self.assertTrue(result["saved"])
            self.assertEqual(check.call_args.args[0]["spec"]["options"], dict(model=str(self.root), language="zh"))
            self.assertEqual(configuration.values(self.settings, "engines")["tts"], "fixture")
            self.call("undo", result["undo_id"])
        self.assertFalse(self.call("list")["selected"]["tts"])

    @unittest.skipUnless(os.environ.get("VOICE_TEST_DEMO_MODELS"), "set VOICE_TEST_DEMO_MODELS")
    def test_two_real_english_archives_from_clean_settings(self):
        models = Path(os.environ["VOICE_TEST_DEMO_MODELS"])
        for recipe in ("zipformer-en", "piper-en"):
            bundle = RECIPES[recipe].bundle
            path = models / (bundle.directory + ".tar.bz2")
            if not path.is_file():
                self.skipTest("set VOICE_TEST_DEMO_MODELS with both source archives")
            lexicon = ("--lexicon", models / bundle.directory / "lexicon.txt") if bundle.lexicon else ()
            report = self.call("setup", recipe, "--archive", path, "--models-dir", self.root, *lexicon)
            self.assertTrue(report["saved"])
            selected = self.call("list")["selected"]
            self.assertEqual(selected["asr"], "transducer")
            self.assertEqual(selected["tts"], "vits" if lexicon else "")
            if lexicon:
                self.assertGreater(report["verification"]["peak"], 0.)
            else:
                self.assertIn("FOX", report["verification"]["transcript"].upper())
                row = self.call("guide", "--asr-dir", report["directory"])["plans"]["asr"]
                self.assertEqual(row["status"], "planned")
                self.assertIn("FOX", self.call(*row["verify"])["verification"]["transcript"].upper())
                self.assertFalse(self.call("list")["selected"]["tts"])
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
        self.assertFalse(self.call("list")["selected"]["tts"])


class ProbeIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_asr_wav_path_needs_no_tts_or_system_voice_and_keeps_transcript_private(self):
        from types import SimpleNamespace
        from voice.audio import wav_bytes
        from voice.probe import run

        request = dict(kind="asr", spec={"name": "fixture"})
        with tempfile.TemporaryDirectory() as directory, \
                patch("voice.plugins.load", return_value=SimpleNamespace(transcribe=lambda _: "测试语音")) as load, \
                patch("voice.probe._sample_audio", side_effect=OSError("no SAPI")) as sample:
            with self.assertRaisesRegex(ValueError, "--wav"):
                await run(request)
            path = Path(directory) / "音频 文件.wav"
            path.write_bytes(wav_bytes(bytes(3200)))
            result = await run(dict(request, wav=str(path), expect="语音"))
            self.assertEqual(result["source"], "file")
            self.assertTrue(result["matched"])
            self.assertNotIn("测试语音", str(result))
            sample.assert_called_once()
            self.assertEqual([c.args for c in load.call_args_list], [("asr", "fixture")] * 2)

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

    async def test_tone_probe_requires_direction_delivery_and_matches_chat(self):
        from tools.check_plugin import check_contract
        from voice.engines import piece_events
        from voice.probe import run

        class Plain:
            def tts_protocol(self):
                return dict(direction_mode="presets", tone_presets={"轻声": "softly"})

            def synthesize(self, text, *, volume, rate):
                raise AssertionError("plain synthesize cannot receive the direction")

        request = dict(kind="tts", spec={"name": "demo"}, expression="<!-- tone: 轻声 -->你好。")
        with patch("voice.plugins.load", return_value=Plain()):
            with self.assertRaisesRegex(ValueError, "stream_pcm"):
                await run(request)
            with self.assertRaisesRegex(ValueError, "stream_turn"):
                check_contract("tts", "demo")

        received = []

        class Directed(Plain):
            def stream_turn(self, turn, first, rest, *, direction=None):
                received.append((first.direction, direction))

                async def audio(piece):
                    yield b"\x00\x20\x00\xe0" * 2400

                return piece_events(turn, first, rest, audio)

        with patch("voice.plugins.load", return_value=Directed()):
            result = await run(request)
        self.assertEqual(result["direction"], "softly")
        self.assertEqual(received, [("softly", "softly")])

    async def test_a_silent_engine_is_not_a_successful_setup(self):
        from types import SimpleNamespace
        from voice.audio import wav_bytes
        from voice.probe import run

        with patch("voice.plugins.load", return_value=SimpleNamespace(synthesize=lambda *a, **k: wav_bytes(bytes(3200)))):
            with self.assertRaisesRegex(ValueError, "有效语音"):
                await run(dict(kind="tts", spec={"name": "demo"}))
