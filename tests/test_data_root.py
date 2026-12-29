"""Exercise the packaged path contract without touching an installed profile."""
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from PySide6.QtWidgets import QApplication

from extensions.companion.voice_companion import computer
from extensions.companion.voice_companion.settings import Bindings, normalize
from extensions.ming_tiny.voice_ming_tiny.client import MingServerClient, _server_environment
from voice import configuration, environment, model_catalog, win_process
from voice.breeze_client import BreezeTTSClient
from voice.config_store import backup_directory
from voice.dictation_log import DictationLogger
from voice.model_ui import ModelDialog
from voice.settings_cli import _parser, execute


class DataRootTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication(["Voice", "-platform", "offscreen"])

    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.local = folder / "本机 用户"
        self.root = folder / "独立 安装"
        self.app = self.root / "app"
        (self.app / "runtime").mkdir(parents=True)
        self.marker = self.app / "Voice.home"
        self.profile = self.app / "Voice.profile"
        self.legacy = self.local / "VoiceFramework"
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(self.local)))
        self.enterContext(patch.object(sys, "executable", str(self.app / "runtime/pythonw.exe")))

    def test_only_the_package_marker_selects_its_parent(self):
        self.assertIsNone(environment.managed_root())
        self.assertEqual(environment.data_root(), self.legacy)
        for token in (b"parent-v1", b"parent-v1\n", b"\xef\xbb\xbfparent-v1\r\n"):
            with self.subTest(token=token):
                self.marker.write_bytes(token)
                self.assertEqual(environment.managed_root(), self.root)
                self.assertEqual(environment.data_root(), self.root)
        self.profile.write_text("trial", encoding="utf8")
        with patch.object(sys, "executable", str(self.app / "Scripts/python.exe")):
            self.assertEqual(environment.managed_root(self.app), self.root)
            self.assertIsNone(environment.managed_root())
            self.assertEqual(environment.data_root(), self.legacy)
            self.assertEqual(configuration.profile_name(), "")
        self.assertFalse(self.local.exists())
        self.assertFalse((self.root / "Profiles").exists())

    def test_invalid_markers_cannot_open_the_legacy_profile_or_its_window(self):
        for token in (b"", b"..", b"C:\\other", b"parent-v2", b" parent-v1", b"parent-v1 ",
                      b"parent-v1\n\n", b"parent-v1\nother", b"parent-v1\0", b"\xff", b"x" * 1024):
            with self.subTest(token=token):
                self.marker.write_bytes(token)
                with self.assertRaisesRegex(ValueError, "Voice.home"):
                    environment.managed_root(self.app)
                with patch.object(configuration, "QSettings") as factory:
                    with self.assertRaisesRegex(ValueError, "Voice.home"):
                        configuration.user_settings()
                    factory.assert_not_called()
        self.marker.unlink()
        self.marker.mkdir()
        with self.assertRaisesRegex(ValueError, "Voice.home"):
            environment.data_root()
        with patch.object(win_process, "_create_event") as create:
            with self.assertRaisesRegex(ValueError, "Voice.home"):
                win_process.SingleInstance.for_profile("")
            create.assert_not_called()

    def test_unmarked_unnamed_profile_keeps_the_original_qt_user_location(self):
        with patch.object(configuration, "QSettings") as factory:
            configuration.user_settings()
            factory.assert_called_once_with(factory.Format.IniFormat, factory.Scope.UserScope, "VoiceFramework", "Voice")
            factory.return_value.setFallbacksEnabled.assert_called_once_with(False)

    def test_inaccessible_marker_and_invalid_profile_never_select_another_ini(self):
        self.marker.write_text("parent-v1", encoding="utf8")
        with patch.object(configuration, "QSettings") as factory:
            for method in ("lstat", "open"):
                with self.subTest(method=method), patch.object(Path, method, side_effect=PermissionError):
                    with self.assertRaises(PermissionError):
                        configuration.user_settings()
            self.profile.write_text("../unsafe", encoding="utf8")
            with self.assertRaisesRegex(ValueError, "Voice.profile"):
                configuration.user_settings()
            factory.assert_not_called()

    def test_writes_and_undo_are_isolated_even_with_the_same_profile_name(self):
        self.profile.write_text("trial-2", encoding="utf8")
        legacy = configuration.user_settings()
        self.assertEqual(Path(legacy.fileName()), self.legacy / "Profiles/Voice-trial-2.ini")
        legacy.setValue("volume", 18)
        legacy.sync()
        self.marker.write_text("parent-v1", encoding="utf8")
        settings = configuration.user_settings()
        path = self.root / "Profiles/Voice-trial-2.ini"
        self.assertEqual(Path(settings.fileName()), path)
        self.assertFalse(settings.fallbacksEnabled())
        self.assertEqual(configuration.profile_name(), "trial-2")
        self.assertEqual(configuration.values(settings, "desktop")["volume"], 100)
        self.assertEqual(DictationLogger(path).path, self.root / "Profiles/logs/dictation-Voice-trial-2.log")
        parser = _parser()
        receipt = execute(settings, parser.parse_args(["set", "desktop", "volume=73"]))
        self.assertEqual(configuration.user_settings().value("volume", type=int), 73)
        self.assertTrue(backup_directory(settings).is_relative_to(self.root / "Profiles"))
        self.assertTrue(backup_directory(settings).is_dir())
        self.profile.unlink()
        unnamed = configuration.user_settings()
        self.assertEqual(Path(unnamed.fileName()), self.root / "Profiles/Voice.ini")
        self.assertFalse(unnamed.fallbacksEnabled())
        self.assertEqual(configuration.profile_name(), "")
        self.assertEqual(configuration.values(unnamed, "desktop")["volume"], 100)
        self.assertFalse(any(configuration.values(unnamed, "engines").values()))
        self.profile.write_text("trial-2", encoding="utf8")
        execute(configuration.user_settings(), parser.parse_args(["undo", receipt["undo_id"]]))
        self.assertEqual(configuration.values(settings, "desktop")["volume"], 100)
        self.marker.unlink()
        self.assertEqual(configuration.user_settings().value("volume", type=int), 18)

    def test_qq_keeps_account_protection_and_profile_identity_in_the_new_directory(self):
        from voice.addons import identity
        from voice.config_store import write_fields
        from voice.qq_credentials import Binding, Bot, read_secret
        from voice.qq_setup_ui import save_binding

        self.marker.write_text("parent-v1", encoding="utf8")
        self.profile.write_text("trial", encoding="utf8")
        settings = configuration.user_settings()
        self.assertEqual(Path(settings.fileName()), self.root / "Profiles/Voice-trial.ini")

        def store(items):
            write_fields(settings, dict(items, channel="qq"))
            return True

        bot = Bot("1001234", "LOCAL_TEST_SECRET")
        save_binding(settings, {}, Binding(bot, "Owner_1"), store)
        reopened = configuration.user_settings()
        path = Path(configuration.values(reopened, "channel.qq")["secret_file"])
        self.assertEqual(path.parent, self.root / "Profiles/QQ")
        self.assertEqual(read_secret(str(path), bot.app_id, "Owner_1"), bot.secret)
        self.assertNotIn(bot.secret.encode(), path.read_bytes())
        self.assertNotIn(bot.secret.encode(), Path(settings.fileName()).read_bytes())
        audience = identity(reopened)
        self.assertEqual(audience["profile"], "trial")
        self.assertNotIn("secret_file", audience["channel"])
        self.assertFalse(self.local.exists())

    def test_model_catalog_dialog_and_setup_agree_and_allow_explicit_destinations(self):
        self.assertEqual(model_catalog.library(), self.legacy / "Models")
        self.marker.write_text("parent-v1", encoding="utf8")
        library = self.root / "Models"
        settings = configuration.user_settings()
        dialog = ModelDialog(None)
        self.addCleanup(dialog.abort)
        self.assertEqual(Path(dialog.location.text()), library)
        parser = _parser()
        self.assertEqual(Path(execute(settings, parser.parse_args(["catalog"]))["library"]), library)
        for args, expected in (([], library), (["--models-dir", str(self.local)], self.local)):
            plan = execute(settings, parser.parse_args(["setup", "qwen3-asr", "--download", "--dry-run", *args]))
            self.assertEqual(Path(plan["directory"]).parent, expected)
        self.assertFalse(library.exists())
        self.assertFalse(self.local.exists())

    def test_extension_storage_and_diagnostics_follow_voice_without_moving_other_apps(self):
        self.marker.write_text("parent-v1", encoding="utf8")
        for profile in ("", "trial-2"):
            if profile:
                self.profile.write_text(profile, encoding="utf8")
            identity = dict(profile=profile, discord={})
            binding = Bindings(normalize({}), identity)
            self.assertEqual(binding.base, self.root / "Companion" / (profile or "default"))
            subdir = f"Voice-{profile}" if profile else ""
            breeze = BreezeTTSClient(self.app)
            self.assertEqual(breeze.voices_dir, self.root / "Breeze" / subdir / "voices")
            self.assertEqual(breeze.log_path, self.root / "Breeze" / subdir / "breeze_server.log")
            self.assertEqual(MingServerClient().log_path, self.root / "MingTiny" / subdir / "ming_server.log")
            locations = computer._operate(dict(action="locations"), lambda: True)
            self.assertEqual(Path(locations["breeze_log"]), breeze.log_path)
            self.assertEqual(locations["folders"]["LOCALAPPDATA"], str(self.local))
            self.assertEqual(environment.plain_environment()["LOCALAPPDATA"], str(self.local))
        custom = Bindings(normalize(dict(directory=str(self.local))), identity)
        self.assertEqual(custom.base, self.local)
        self.assertEqual(custom.audience, binding.audience)
        self.assertEqual(MingServerClient(log_path=self.local / "m.log").log_path, self.local / "m.log")
        breeze = BreezeTTSClient(self.app, voices_dir=self.local, log_path=self.local / "b.log")
        self.assertEqual((breeze.voices_dir, breeze.log_path), (self.local, self.local / "b.log"))
        self.assertFalse(self.local.exists())
        self.assertEqual(list(self.root.iterdir()), [self.app])

    def test_ming_compiler_caches_follow_only_the_managed_child(self):
        with patch.dict(os.environ):
            for key in ("TRITON_CACHE_DIR", "TORCHINDUCTOR_CACHE_DIR"):
                os.environ.pop(key, None)
                self.assertNotIn(key, _server_environment())
            self.marker.write_text("parent-v1", encoding="utf8")
            cache = self.root / "MingTiny/Cache"
            child = _server_environment()
            self.assertEqual(Path(child["TRITON_CACHE_DIR"]), cache / "triton")
            self.assertEqual(Path(child["TORCHINDUCTOR_CACHE_DIR"]), cache / "torch")
            self.assertNotIn("TORCHINDUCTOR_CACHE_DIR", os.environ)
            os.environ["TRITON_CACHE_DIR"] = str(self.local)
            self.assertEqual(_server_environment()["TRITON_CACHE_DIR"], str(self.local))

    def test_extensions_fall_back_only_when_the_host_lacks_the_api(self):
        self.profile.write_text("trial", encoding="utf8")
        binding = Bindings(normalize({}), dict(profile="trial", discord={}))
        with patch("voice.environment", SimpleNamespace(profile_name=environment.profile_name)):
            self.assertEqual(binding.base, self.legacy / "Companion/trial")
            self.assertEqual(MingServerClient().log_path, self.legacy / "MingTiny/Voice-trial/ming_server.log")
            locations = computer._operate(dict(action="locations"), lambda: True)
            self.assertEqual(Path(locations["breeze_log"]), self.legacy / "Breeze/Voice-trial/breeze_server.log")
        self.marker.write_text("other", encoding="utf8")
        for resolve in (configuration.user_settings, model_catalog.library, lambda: binding.base,
                        MingServerClient, lambda: BreezeTTSClient(self.app)):
            with self.subTest(resolve=resolve), self.assertRaisesRegex(ValueError, "Voice.home"):
                resolve()
        self.assertFalse(self.local.exists())

    def test_same_named_installations_share_the_hotkey_lock_but_never_raise_each_other(self):
        base = f"Local\\VoiceHomeTest_{uuid.uuid4().hex}"
        self.enterContext(patch.object(win_process, "MUTEX_NAME", base))
        self.enterContext(patch.object(win_process, "RAISE_EVENT_NAME", base + "_UI"))
        self.marker.write_text("parent-v1", encoding="utf8")
        other = self.root.parent / "另一份 安装/app"
        other.mkdir(parents=True)
        (other / "Voice.home").write_text("parent-v1", encoding="utf8")
        instance = win_process.SingleInstance.for_profile
        with instance("trial") as first:
            self.assertTrue(first.primary)
            with instance("TRIAL") as same:
                self.assertTrue(same.raise_event_present)
                same.request_raise()
                self.assertTrue(first.take_raise_request())
            for app in (other, self.root.parent / "legacy"):
                with patch.object(sys, "executable", str(app / "runtime/python.exe")), instance("trial") as second:
                    self.assertFalse(second.primary)
                    self.assertFalse(second.raise_event_present)
                    second.request_raise()
                    self.assertFalse(first.take_raise_request())
