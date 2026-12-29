"""Standalone and running-panel configuration with temporary profiles only."""
import os
os.environ["QT_QPA_PLATFORM"] = "offscreen"

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from voice import configuration as config
from voice.config_store import backup_directory, revision
from voice.control import ControllerHost, dispatch, transact
from voice.desktop import VoicePanel
from voice.preferences import OptionsDialog, cli_presets
from voice.settings_cli import _parser, execute


def request(settings, edits, **kwargs):
    return dict(action="apply", expected=revision(settings), patch=edits, **kwargs)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())) / "新 设置"
        self.home.mkdir()
        self.settings = QSettings(str(self.home / "fixture.ini"), QSettings.Format.IniFormat)
        self.settings.setFallbacksEnabled(False)

    def call(self, *args):
        return execute(self.settings, _parser().parse_args(args))

    def test_profiles_are_local_and_the_clean_install_has_no_personal_defaults(self):
        with patch.object(sys, "executable", str(self.home / "runtime" / "python.exe")):
            self.assertEqual(config.profile_name(), "")
            marker = self.home / "Voice.profile"
            marker.write_text("trial-2", encoding="utf8")
            self.assertEqual(config.profile_name(), "trial-2")
            marker.write_text("../other", encoding="utf8")
            with self.assertRaises(ValueError):
                config.profile_name()
        self.assertEqual(self.call("list")["selected"], {"asr": "", "tts": "", "agent": "", "channel": ""})
        self.assertEqual(self.call("schema", "engines")["fields"]["tts"]["default"], "")
        self.assertFalse(self.call("get", "desktop")["values"]["preload_asr"])
        self.assertFalse(self.call("get", "desktop")["values"]["preload_tts"])

    def test_named_profiles_keep_their_model_voice_caches_and_logs_separate(self):
        from voice.breeze_client import BreezeTTSClient
        with patch.dict(os.environ, LOCALAPPDATA=str(self.home)), \
                patch.object(sys, "executable", str(self.home / "runtime" / "python.exe")):
            default = BreezeTTSClient(self.home)
            marker = self.home / "Voice.profile"
            marker.write_text("trial-2", encoding="utf8")
            own = BreezeTTSClient(self.home)
            marker.write_text("trial-3", encoding="utf8")
            third = BreezeTTSClient(self.home)
            self.assertEqual(default.voices_dir, self.home / "VoiceFramework/Breeze/voices")
            self.assertEqual(own.voices_dir, self.home / "VoiceFramework/Breeze/Voice-trial-2/voices")
            self.assertNotEqual(own.log_path, third.log_path)
            self.assertNotEqual(own.voices_dir, third.voices_dir)
            self.assertFalse(own.voices_dir.exists())

    def test_discovery_and_small_changes_keep_every_untouched_parameter(self):
        groups = self.call("list")["groups"]
        self.assertIn("tts.breeze", groups)
        self.assertIn("agent.cli", groups)
        self.assertIn("channel.discord", groups)
        fields = self.call("schema", "tts.breeze")["fields"]
        self.assertEqual(fields["temperature"]["default"], 0.78)
        self.assertEqual(fields["top_p"]["max"], 1)
        self.assertEqual(fields["ref_audio"]["type"], "file")
        self.call("set", "tts.breeze", "ref_audio=voice.wav", "ref_text=你好，世界。", "top_p=0.91")
        before = revision(self.settings)
        plan = self.call("set", "tts.breeze", "temperature=0.82", "top_k=31", "--dry-run")
        self.assertEqual(revision(self.settings), before)
        self.assertNotIn("undo_id", plan)
        result = self.call("set", "tts.breeze", "temperature=0.82", "top_k=31", "--if-revision", before)
        self.assertEqual(result["changed"], ["options/tts/breeze"])
        self.assertNotIn("voice.wav", json.dumps(result))
        self.assertNotIn("ref_text", self.call("get", "tts.breeze", "temperature")["values"])
        self.assertEqual(self.call("get", "tts.breeze", "top_k", "ref_text", "top_p")["values"],
                         dict(top_k=31, ref_text="你好，世界。", top_p=0.91))
        with self.assertRaisesRegex(ValueError, "变化"):
            self.call("set", "desktop", "volume=20", "--if-revision", before)
        self.call("set", "desktop", "volume=70")
        self.call("undo", result["undo_id"])
        self.assertEqual(config.values(self.settings, "desktop")["volume"], 70)
        self.assertEqual(config.values(self.settings, "tts.breeze"),
                         dict(ref_audio="voice.wav", ref_text="你好，世界。", top_p=0.91))
        with self.assertRaises(ValueError):
            self.call("undo", result["undo_id"])

    def test_idle_release_is_opt_in_and_reversible_per_supported_engine(self):
        for group in ("asr.qwen3_asr", "asr.omni_30b", "asr.capswriter", "asr.transducer", "tts.breeze", "tts.vits"):
            with self.subTest(group=group):
                field = self.call("schema", group)["fields"]["idle_minutes"]
                self.assertEqual((field["default"], field["min"], field["max"]), (0, 0, 1440))
                before = revision(self.settings)
                self.call("set", group, "idle_minutes=10", "--dry-run")
                with self.assertRaises(ValueError):
                    self.call("set", group, "idle_minutes=-1")
                self.assertEqual(revision(self.settings), before)
                receipt = self.call("set", group, "idle_minutes=10")
                self.assertEqual(self.call("get", group, "idle_minutes")["values"]["idle_minutes"], 10)
                self.call("undo", receipt["undo_id"])
                self.assertEqual(self.call("get", group, "idle_minutes")["values"]["idle_minutes"], 0)

    def test_qwen_relisten_is_optional_and_has_selective_undo(self):
        group = "asr.qwen3_asr"
        fields = self.call("schema", group)["fields"]
        self.assertFalse(fields["relisten"]["default"])
        self.assertEqual(fields["relisten_words"]["default"], "")
        self.call("set", group, "backend=gguf", "vocabulary=固定提示")
        before = revision(self.settings)
        words = "海兰|海蓝 ~~~ 画室\nCloudPad|克劳德派"
        change = ("set", group, "relisten=true", "relisten_words=" + words)
        self.call(*change, "--dry-run")
        self.assertEqual(revision(self.settings), before)
        with self.assertRaises(ValueError):
            self.call("set", group, "relisten=true", "relisten_words=|别名")
        self.assertEqual(revision(self.settings), before)
        receipt = self.call(*change, "--if-revision", before)
        self.assertEqual(self.call("get", group, "relisten", "relisten_words")["values"],
                         {"relisten": True, "relisten_words": words})
        self.call("set", group, "temperature=0.3")
        self.call("undo", receipt["undo_id"])
        self.assertEqual(config.values(self.settings, group),
                         {"backend": "gguf", "vocabulary": "固定提示", "temperature": 0.3})

    def test_undo_one_sampling_parameter_keeps_later_edits_in_the_same_group(self):
        first = self.call("set", "tts.breeze", "temperature=0.65")
        self.call("set", "tts.breeze", "top_k=45")
        undone = self.call("undo", first["undo_id"])
        self.assertEqual(config.values(self.settings, "tts.breeze"), {"top_k": 45})
        self.call("undo", undone["undo_id"])
        self.assertEqual(config.values(self.settings, "tts.breeze"), {"temperature": 0.65, "top_k": 45})
        first = self.call("set", "cli.agy", "model=test")
        self.call("set", "cli.agy", "effort=medium")
        self.call("undo", first["undo_id"])
        self.assertEqual(config.values(self.settings, "cli.agy"), {"effort": "medium"})

    def test_breeze_reference_selection_is_atomic_and_reversible(self):
        group = "tts.breeze"
        self.call("set", group, "ref_audio=one.wav", "ref_text=早上好。")
        self.assertEqual(self.call("get", group, "ref_language")["values"]["ref_language"], "zh")
        before = revision(self.settings)
        with self.assertRaisesRegex(ValueError, "英文"):
            self.call("set", group, "ref_language=en", "ref_audio_en=two.wav")
        self.assertEqual(revision(self.settings), before)
        self.call("set", group, "ref_audio_en=two.wav", "ref_text_en=Good morning.")
        result = self.call("set", group, "ref_language=en")
        self.assertEqual(config.values(self.settings, group)["ref_language"], "en")
        self.call("set", group, "top_k=38")
        self.call("undo", result["undo_id"])
        self.assertEqual(self.call("get", group, "ref_language")["values"]["ref_language"], "zh")
        self.assertEqual(config.values(self.settings, group), dict(ref_audio="one.wav", ref_text="早上好。",
                         ref_audio_en="two.wav", ref_text_en="Good morning.", top_k=38))

    def test_undo_rejects_provider_change_that_would_move_a_program(self):
        first = self.call("set", "agent.cli", "provider=agy", "model=branch")
        self.call("set", "agent.cli", "executable=other.exe")
        with self.assertRaisesRegex(ValueError, "更改"):
            self.call("undo", first["undo_id"])
        self.assertEqual(config.values(self.settings, "agent.cli")["executable"], "other.exe")

    def test_undoing_a_switch_uses_latest_provider_settings_and_keeps_them_on_next_save(self):
        switch = self.call("set", "agent.cli", "provider=agy", "model=branch")
        self.call("set", "cli.codex", "model=updated-default")
        self.call("undo", switch["undo_id"])
        self.assertEqual(self.call("get", "agent.cli", "model")["values"]["model"], "updated-default")
        self.call("set", "agent.cli", "effort=medium")
        self.assertEqual(self.call("get", "cli.codex", "model")["values"]["model"], "updated-default")

    def test_undoing_inactive_preset_after_selecting_it_updates_both_views(self):
        initial = self.call("set", "cli.agy", "model=example")
        self.call("set", "agent.cli", "provider=agy")
        reverted = self.call("undo", initial["undo_id"])
        for group in ("agent.cli", "cli.agy"):
            self.assertEqual(self.call("get", group, "model")["values"]["model"], "")
        self.call("undo", reverted["undo_id"])
        self.assertEqual(self.call("get", "agent.cli", "model")["values"]["model"], "example")

    def test_selective_undo_rechecks_related_fields_before_writing(self):
        self.call("set", "tts.breeze", "port=28088", "ws_port=28089")
        first = self.call("set", "tts.breeze", "port=28090")
        self.call("set", "tts.breeze", "ws_port=28088")
        for flags in (("--dry-run",), ()):
            with self.assertRaisesRegex(ValueError, "端口"):
                self.call("undo", first["undo_id"], *flags)
        self.assertEqual(config.values(self.settings, "tts.breeze"), {"port": 28090, "ws_port": 28088})
        self.call("set", "channel.discord", "profiles=two=2")
        with self.assertRaisesRegex(ValueError, "频道"):
            self.call("set", "channel.discord", "commands=abc=unknown")

    def test_undo_rejects_wrong_types_even_if_values_have_the_same_string_representation(self):
        first = self.call("set", "desktop", "volume=1")
        file = backup_directory(self.settings) / (first["undo_id"] + ".json")
        for key, bad in (("before", False), ("before", ""), ("after", [1]), ("before", 160)):
            entry = dict(before={"volume": 50}, after={"volume": 1})
            entry[key]["volume"] = bad
            file.write_text(json.dumps(entry), encoding="utf8")
            with self.assertRaises(ValueError):
                self.call("undo", first["undo_id"])
            self.assertEqual(config.values(self.settings, "desktop")["volume"], 1)

    def test_offline_writer_removes_stale_endpoint_after_crash(self):
        marker = Path(self.settings.fileName() + ".control")
        marker.write_text("voice-config-" + "a" * 32, encoding="ascii")
        self.call("set", "desktop", "volume=38")
        self.assertFalse(marker.exists())
        self.assertEqual(self.call("get", "desktop", "volume")["values"]["volume"], 38)

    def test_invalid_patch_and_duplicate_fields_are_atomic(self):
        rev = revision(self.settings)
        for bad in ({"tts.breeze": {"temperature": 8}}, {"audio": {"outdoor": "false"}},
                    {"desktop": {"speed": 1.159}}, {"agent.cli": {"args": "123"}},
                    {"engines": {"asr": "bad-value"}}, {"dictation": {"rules": "broken"}},
                    {"tts.breeze": {"ws_port": 28088}}, {"t3": {"projects": {"bad": "true"}}},
                    {"channel.discord": {"token": "not-a-field"}}, {"reading": {"snippets": [1]}},
                    {"channel.discord": {"token_file": "unexpected-literal"}},
                    {"tts.breeze": {"top_p": float("nan")}}, {"desktop": {"volume": True}}):
            with self.subTest(invalid=bad), self.assertRaises(ValueError):
                transact(self.settings, request(self.settings, {"engines": {"tts": "breeze"}, **bad}))
            self.assertEqual(revision(self.settings), rev)
        with self.assertRaisesRegex(ValueError, "重复"):
            self.call("set", "desktop", "speed=1.0", "speed=1.1")
        tmp = self.home / "demo.json"
        tmp.write_text('{"desktop":{"volume":10, "volume":20}}', encoding="utf-8-sig")
        with self.assertRaisesRegex(ValueError, "重复"):
            self.call("apply", str(tmp))
        self.assertFalse(backup_directory(self.settings).exists())
        self.assertFalse(self.settings.allKeys())

    def test_codex_window_uses_existing_args_and_retires_legacy_only_on_edit(self):
        key = "options/extension/companion"
        self.assertEqual(self.call("get", "cli.codex", "args")["values"], {"args": "[]"})
        self.assertFalse(self.settings.allKeys())
        self.settings.setValue(key, '{"daily_astra_544k":true,"reading":true}')
        self.call("set", "agent.cli", "provider=agy", 'args=["-c","model_context_window=-1"]')
        self.call("set", "cli.codex", 'args=["-c","other=1"]')
        before = revision(self.settings)
        for invalid in ("", "-1", "0", "true", "3.5", "9223372036854775808", "1 extra"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "正整数"):
                self.call("set", "cli.codex", f'args=["-c","model_context_window={invalid}"]')
        args = '["-c","other=1","--config","model_context_window=600000"]'
        self.call("set", "cli.codex", "args=" + args, "--dry-run")
        self.assertEqual(revision(self.settings), before)
        self.assertTrue(json.loads(self.settings.value(key))["daily_astra_544k"])
        change = self.call("set", "cli.codex", "args=" + args)
        self.assertEqual(json.loads(self.settings.value(key)), {"reading": True})
        self.call("undo", change["undo_id"])
        self.assertTrue(json.loads(self.settings.value(key))["daily_astra_544k"])
        reset = self.call("set", "cli.codex", "args=[]")
        self.assertNotIn("daily_astra_544k", json.loads(self.settings.value(key)))
        self.call("undo", reset["undo_id"])
        self.call("set", "agent.cli", "provider=codex", "args=" + args)
        self.assertEqual(self.call("get", "cli.codex", "args")["values"]["args"], args)
        self.call("set", "cli.codex", "args=[]")
        self.assertEqual(self.call("get", "agent.cli", "args")["values"]["args"], "[]")
        self.assertEqual(json.loads(self.settings.value(key)), {"reading": True})

    def test_provider_specific_lookups_reflect_the_shared_directory(self):
        edits = {"agent.cli": dict(provider="codex", cwd="shared", model="first"),
                 "cli.agy": dict(model="different", args='["--other"]', effort="high"),
                 "engines": dict(agent="cli")}
        transact(self.settings, request(self.settings, edits))
        self.call("set", "agent.cli", "provider=agy")
        self.assertEqual(config.values(self.settings, "agent.cli"),
                         dict(provider="agy", model="different", args='["--other"]', effort="high", cwd="shared"))
        self.call("set", "cli.codex", "model=second")
        self.assertEqual(config.values(self.settings, "agent.cli")["model"], "different")
        self.call("set", "agent.cli", "provider=codex")
        self.assertEqual(config.values(self.settings, "agent.cli")["model"], "second")
        self.assertEqual(config.values(self.settings, "agent.cli")["cwd"], "shared")
        self.assertNotIn("args", config.values(self.settings, "agent.cli"))
        self.assertEqual(cli_presets(self.settings)["agy"]["model"], "different")

    def test_extension_schema_and_ui_settings_preserve_extra_plugin_values(self):
        spec = [dict(key="mode", label="选择", type="choice", choices=[["A", 1], ["B", 2]]),
                dict(key="threshold", type="float", min=0, max=2, decimals=2)]
        saved = "options/asr/synthetic"
        self.settings.setValue(saved, '{"extra":"retained"}')
        with patch("voice.plugins.names", return_value=["synthetic"]):
            change = request(self.settings, {"asr.synthetic": {"mode": 2}}, schemas={"asr.synthetic": spec})
            transact(self.settings, change)
            self.assertEqual(config.values(self.settings, "asr.synthetic"), {"mode": 2, "extra": "retained"})
        entries = {"audio": {"input": dict(name="temporary", index=2)},
                   "dictation": {"hotwords": "Voice", "rules": "a = b"},
                   "reading": {"snippets": [{"label": "试音", "text": "你好"}]},
                   "t3": {"projects": {"Fixture": False}, "launcher": "example.cmd", "reply_mode": "manual"}}
        transact(self.settings, request(self.settings, entries))
        for key in entries:
            self.assertEqual(config.values(self.settings, key), entries[key])

    def test_t3_reply_scope_is_explicit_validated_and_reversible(self):
        self.assertEqual(self.call("schema", "t3")["fields"]["reply_mode"]["default"], "manual")
        self.assertEqual(self.call("get", "t3", "reply_mode")["values"], {"reply_mode": "manual"})
        for bad in ("all", "true", "AUTO"):
            with self.assertRaises(ValueError):
                self.call("set", "t3", "reply_mode=" + bad)
        self.call("set", "t3", "reply_mode=auto", "--dry-run")
        self.assertFalse(self.settings.contains("t3/reply_mode"))
        change = self.call("set", "t3", "reply_mode=auto")
        self.assertEqual(self.call("get", "t3", "reply_mode")["values"], {"reply_mode": "auto"})
        self.call("set", "t3", 'projects={"Example":true}')
        self.call("undo", change["undo_id"])
        self.assertEqual(self.call("get", "t3", "reply_mode", "projects")["values"],
                         {"reply_mode": "manual", "projects": {"Example": True}})

    def test_forged_or_stale_backup_cannot_remove_an_unrelated_key(self):
        self.settings.setValue("unrelated", "keep")
        result = self.call("set", "desktop", "speed=1.17")
        backup = result["undo_id"]
        self.call("set", "desktop", "speed=1.18")
        with self.assertRaises(ValueError):
            self.call("undo", backup)
        for key in ("", "unrelated", "options/asr/../app"):
            (backup_directory(self.settings) / (backup + ".json")).write_text(
                json.dumps({"before": {key: None}, "after": {key: self.settings.value(key)}}))
            with self.assertRaises(ValueError):
                self.call("undo", backup)
        self.assertEqual(self.settings.value("unrelated"), "keep")
        self.assertEqual(config.values(self.settings, "desktop")["speed"], 1.18)

    def test_qq_configuration_and_scoped_extension_access(self):
        fields = self.call("schema", "channel.qq")["fields"]
        self.assertEqual(fields["channel"]["default"], "c2c")
        self.assertEqual(fields["mode"]["default"], "text")
        self.assertFalse(self.call("get", "channel_access.qq")["values"]["extensions"])
        self.call("set", "channel.qq", "guild=10001", "user=example", "channel=c2c")
        self.call("set", "channel_access.qq", "extensions=true")
        with self.assertRaises(ValueError):
            self.call("set", "channel.qq", "mode=group")
        result = self.call("set", "channel.qq", "mode=both", "echo=true")
        self.assertFalse(self.call("get", "channel_access.qq")["values"]["extensions"])
        self.call("undo", result["undo_id"])
        self.assertTrue(self.call("get", "channel_access.qq")["values"]["extensions"])

    def test_minimal_qq_binding_resolves_one_route_without_changing_stored_grant(self):
        from voice.addons import identity
        from voice.channel_api import extension_identity, validate_audience
        from voice.qq import QQ

        self.call("set", "engines", "channel=qq")
        self.assertEqual(identity(self.settings)["channel"]["channel"], "")
        self.assertEqual(config.values(self.settings, "channel.qq"), {})
        minimal = dict(guild="123456", user="test_1234", secret_file=str(self.home / "binding.dat"))
        self.call("set", "channel.qq", *(f"{key}={value}" for key, value in minimal.items()))
        self.assertFalse(config.values(self.settings, "channel_access.qq")["extensions"])
        self.call("set", "channel_access.qq", "extensions=true")
        key = "options/channel/qq"
        original = self.settings.value(key)
        self.assertEqual(json.loads(original), minimal)
        stored = config.values(self.settings, "channel.qq")
        adapter = QQ()
        adapter.configure(stored)
        validate_audience(adapter, adapter.profiles, stored)
        self.assertEqual(adapter.profiles["default"].channel_id, "c2c")
        local = identity(self.settings)
        self.assertEqual(local, extension_identity("qq", stored, config.profile_name()))
        self.assertEqual(local["channel"]["channel"], "c2c")
        self.assertNotIn("secret_file", local["channel"])
        self.assertEqual(self.settings.value(key), original)
        self.assertEqual(stored, minimal)
        self.assertTrue(config.values(self.settings, "channel_access.qq")["extensions"])

        # An explicit panel save is still a different raw grant, even for the same route.
        self.settings.setValue(key, json.dumps(dict(minimal, channel="c2c")))
        self.assertEqual(identity(self.settings), local)
        self.assertFalse(config.values(self.settings, "channel_access.qq")["extensions"])
        self.settings.setValue(key, original)
        self.assertTrue(config.values(self.settings, "channel_access.qq")["extensions"])

    def test_channel_access_is_scoped_to_the_plugin_and_bound_to_its_options(self):
        group = "channel_access.fixture"
        with patch("voice.plugins.names", side_effect=lambda kind: ["fixture", "discord"] if kind == "channel" else []):
            groups = self.call("list")["groups"]
            self.assertIn(group, groups)
            self.assertNotIn("channel_access.discord", groups)
            self.assertEqual(self.call("get", group)["values"], dict(auto_connect=False, extensions=False))
            self.settings.setValue("options/channel/fixture", json.dumps(dict(user="a", secret="local")))
            changed = self.call("set", group, "auto_connect=true", "extensions=true")
            self.assertEqual(self.call("get", group)["values"], dict(auto_connect=True, extensions=True))
            self.assertNotIn("local", self.settings.value("options/channel_access/fixture"))
            self.assertFalse(config.values(self.settings, "desktop")["auto_connect_discord"])
            self.settings.setValue("options/channel/fixture", json.dumps(dict(user="b", secret="local")))
            self.assertEqual(self.call("get", group)["values"], dict(auto_connect=True, extensions=False))
            self.call("undo", changed["undo_id"])
            self.assertEqual(self.call("get", group)["values"], dict(auto_connect=False, extensions=False))

    def test_companion_watch_interval_settings_support_schema_set_get_and_undo(self):
        companion_dir = str(Path(__file__).resolve().parents[1] / "extensions/companion")
        if companion_dir not in sys.path:
            sys.path.insert(0, companion_dir)
        from voice_companion.settings import fields as companion_fields

        def fake_names(kind):
            return ["companion"] if kind == "extension" else []

        def fake_describe(kind, name):
            if (kind, name) == ("extension", "companion"):
                return companion_fields()
            raise ValueError(name)

        real_fields = config.fields
        with (patch("voice.plugins.names", side_effect=fake_names),
              patch("voice.plugins.describe", side_effect=fake_describe),
              patch("voice.configuration.fields",
                    side_effect=lambda g, describe=fake_describe: real_fields(g, describe=fake_describe))):
            schema_res = self.call("schema", "extension.companion")
            self.assertNotIn("daily_astra_544k", schema_res["fields"])
            for key in ("game_capture_interval", "game_send_interval",
                        "screen_capture_interval", "screen_send_interval", "watch_silent"):
                self.assertIn(key, schema_res["fields"])
            set_res = self.call(
                "set", "extension.companion",
                "game_capture_interval=20", "game_send_interval=45",
                "screen_capture_interval=15", "screen_send_interval=90", "watch_silent=false",
            )
            self.assertTrue(set_res["changed"])
            undo_id = set_res["undo_id"]
            self.assertTrue(undo_id)
            get_res = self.call(
                "get", "extension.companion",
                "game_capture_interval", "game_send_interval",
                "screen_capture_interval", "screen_send_interval", "watch_silent",
            )
            self.assertEqual(get_res["values"], dict(
                game_capture_interval=20, game_send_interval=45,
                screen_capture_interval=15, screen_send_interval=90, watch_silent=False,
            ))
            with self.assertRaises(ValueError):
                self.call("set", "extension.companion", "game_capture_interval=1")
            undo_res = self.call("undo", undo_id)
            self.assertTrue(undo_res["changed"])
            after_undo = self.call(
                "get", "extension.companion",
                "game_capture_interval", "game_send_interval", "watch_silent",
            )
            self.assertEqual(after_undo["values"], dict(
                game_capture_interval=30, game_send_interval=60, watch_silent=True,
            ))


class LiveConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.prefs = QSettings(str(self.root / "test.ini"), QSettings.Format.IniFormat)
        self.host = self.enterContext(ControllerHost(self.prefs))
        self.panel = self.host.panel = VoicePanel(self.prefs)
        self.addCleanup(self.panel.close)
        self.addCleanup(self.panel.shutdown)
        self.panel.show_page("settings")
        self.panel.show()
        self.app.processEvents()

    def test_idle_controls_apply_immediately_without_cancelling_load_or_ignoring_a_channel_model(self):
        panel = self.panel
        self.cli("set", "engines", "asr=qwen3_asr")
        label = panel._load_labels["asr"]
        label.setText("加载中…")
        with patch.object(panel.service, "set_idle_minutes") as update, \
                patch.object(panel.service, "cancel_preload") as cancel:
            changed = self.cli("set", "asr.qwen3_asr", "idle_minutes=5")
            self.assertEqual(changed["applied"], "ready")
            update.assert_called_once_with("asr", "qwen3_asr", 5)
            self.assertEqual(label.text(), "加载中…")
            self.cli("set", "asr.omni_30b", "idle_minutes=20")
            update.assert_called_with("asr", "omni_30b", 20)
            self.cli("undo", changed["undo_id"])
            update.assert_called_with("asr", "qwen3_asr", None)
            cancel.assert_not_called()
        self.assertIsNone(panel.service.process)

    def test_timer_only_dialog_edit_preserves_sparse_options(self):
        panel = self.panel
        self.cli("apply", "-", data={"engines": {"asr": "qwen3_asr"}, "asr.qwen3_asr": {"threads": 2}})
        dialog = OptionsDialog(panel, "asr", "qwen3_asr", {"threads": 2}, schema=config.fields("asr.qwen3_asr"))
        self.addCleanup(dialog.close)
        self.assertIn("资源", dialog.sections)
        dialog.fields["idle_minutes"].setValue(12)
        with patch("voice.desktop.OptionsDialog", return_value=dialog), patch.object(dialog, "exec", return_value=1), \
                patch.object(panel, "_change_asr_selection") as switch, patch.object(panel.service, "set_idle_minutes") as update:
            panel._options("asr")
            switch.assert_not_called()
            update.assert_called_once_with("asr", "qwen3_asr", 12)
        self.assertEqual(panel.spec("asr")["options"], {"threads": 2, "idle_minutes": 12})

    def test_qwen_relisten_form_keeps_words_when_disabled_and_rejects_invalid_lines(self):
        saved = {"backend": "gguf", "relisten": True, "relisten_words": "海兰|海蓝\nAlpha|阿尔法",
                 "vocabulary": "普通提示"}
        dialog = OptionsDialog(self.panel, "asr", "qwen3_asr", saved, schema=config.fields("asr.qwen3_asr"))
        self.addCleanup(dialog.close)
        self.assertTrue(dialog.fields["relisten"].isChecked())
        dialog.fields["relisten"].setChecked(False)
        self.assertFalse(dialog.options()["relisten"])
        self.assertEqual(dialog.options()["relisten_words"], saved["relisten_words"])
        self.assertEqual(dialog.options()["vocabulary"], "普通提示")
        dialog.fields["relisten"].setChecked(True)
        dialog.fields["relisten_words"].setPlainText("|坏数据")
        dialog.accept()
        self.assertFalse(dialog.result())
        self.assertIn("目标词", dialog.hint.text())
        dialog.fields["relisten_words"].setPlainText(saved["relisten_words"])
        dialog.accept()
        self.assertTrue(dialog.result())

    def cli(self, *args, data=None, success=True):
        script = ("import sys;from PySide6.QtCore import QSettings;from voice.settings_cli import main;"
                  "sys.exit(main(sys.argv[2:],settings=QSettings(sys.argv[1],QSettings.Format.IniFormat)))")
        command = [sys.executable, "-B", "-c", script, self.prefs.fileName(), *args]
        with tempfile.TemporaryFile() as stdin, tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            if data is not None:
                stdin.write(json.dumps(data).encode("ascii"))
                stdin.seek(0)
            child = subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1],
                                     stdin=stdin, stdout=out, stderr=err, creationflags=subprocess.CREATE_NO_WINDOW)
            deadline = time.monotonic() + 25
            while child.poll() is None:
                self.app.processEvents()
                if time.monotonic() > deadline:
                    child.kill()
                    self.fail("controller timed out")
                time.sleep(0.002)
            out.seek(0)
            err.seek(0)
            stdout, stderr = out.read(), err.read()
        self.assertEqual(child.returncode, 0 if success else 1, (stdout, stderr))
        return json.loads(stdout)

    def test_agent_errors_are_structured_without_a_partial_write(self):
        before = self.cli("status")["revision"]
        for args in (("setup",), ("get", "does.not.exist"), ("set", "tts.breeze", "temperature=NaN"),
                     ("verify", "asr", "--timeout", "wrong"), ("extension", "absent", "help")):
            with self.subTest(args=args):
                result = self.cli(*args, success=False)
                self.assertFalse(result["ok"])
                self.assertTrue(result["error"])
        self.assertEqual(self.cli("status")["revision"], before)

    def test_agent_guide_tracks_open_panel_without_exposing_its_options(self):
        saved = self.cli("apply", "-", data={"engines": {"asr": "capswriter"},
                                            "tts.breeze": {"ref_text": "私有逐字稿"}})
        guide = self.cli("guide", "--asr", "CapsWriter", "--tts", "Windows 系统语音")
        self.assertEqual(guide["guide_version"], 1)
        self.assertEqual(guide["revision"], saved["revision"])
        self.assertEqual(guide["selected"]["asr"], "capswriter")
        self.assertFalse(guide["selected"]["tts"])
        self.assertEqual(guide["plans"]["tts"]["setup"], ["setup", "tts.windows"])
        self.assertNotIn("私有逐字稿", str(guide))
        self.assertFalse(self.panel.tts.currentData())
        self.assertIsNone(self.panel.service.process)

    def test_t3_scope_updates_open_panel_and_retains_the_manual_list(self):
        panel = self.panel
        projects = {"Example": True, "Other": False}
        self.cli("apply", "-", data={"engines": {"tts": "windows"}, "t3": {"projects": projects}})
        self.assertTrue(panel.reply_mode.buttons["manual"].isChecked())
        self.assertTrue(panel.manual_projects.isVisible())
        change = self.cli("set", "t3", "reply_mode=auto")
        self.assertTrue(panel.reply_mode.buttons["auto"].isChecked())
        self.assertFalse(panel.manual_projects.isVisible())
        self.assertTrue(panel.reply_hint.isVisible())
        self.cli("undo", change["undo_id"])
        self.assertTrue(panel.manual_projects.isVisible())
        panel.reply_mode.buttons["auto"].click()
        self.assertEqual(self.cli("get", "t3", "reply_mode")["values"], {"reply_mode": "auto"})
        panel.reply_mode.buttons["manual"].click()
        self.assertEqual({k: v.isChecked() for k, v in panel.hook_switches.items()}, projects)
        with patch.object(panel, "_store", return_value=False):
            panel.reply_mode.buttons["auto"].click()
        self.assertTrue(panel.reply_mode.buttons["manual"].isChecked())

    def test_large_utf8_payload_round_trips_with_open_panel(self):
        sample = "语气、读音，标点。ABC\n" * 6500
        before = self.cli("get", "tts.breeze", "ref_text")
        response = self.cli("apply", "-", data={"tts.breeze": {"ref_text": sample}})
        self.assertTrue(response["changed"])
        self.assertEqual(self.cli("get", "tts.breeze", "ref_text")["values"]["ref_text"], sample)
        self.cli("undo", response["undo_id"])
        self.assertEqual(self.cli("get", "tts.breeze", "ref_text")["values"], before["values"])

    def test_new_process_updates_an_open_panel_and_undo_restores_it(self):
        panel = self.panel
        self.assertTrue(self.cli("status")["running"])
        edits = {"desktop": {"volume": 75, "speed": 1.15, "direct": True, "narrate": False},
                 "engines": {"agent": "cli", "asr": "omni_30b", "tts": "breeze"},
                 "agent.cli": {"provider": "codex", "model": "test", "effort": "high"},
                 "reading": {"snippets": [dict(label="示例", text="你好")]},
                 "t3": {"projects": {"test-directory": False}},
                 "tts.breeze": {"top_k": 44, "temperature": 0.73, "ref_text": "不可出现在更改摘要中"}}
        saved = self.cli("apply", "-", data=edits)
        self.assertTrue(saved["running"])
        self.assertNotIn("ref_text", str(saved))
        self.assertTrue(panel.direct.isChecked())
        self.assertFalse(panel.narration.isChecked())
        self.assertEqual((panel.volume.slider.value(), panel.rate.slider.value()), (75, 115))
        self.assertEqual(panel.tts.currentData(), "breeze")
        self.assertEqual(panel._snippets, edits["reading"]["snippets"])
        self.assertEqual(panel.projects, edits["t3"]["projects"])
        self.assertTrue(panel.agent_choices.effort.buttons["high"].isChecked())
        self.assertEqual(panel.agent_choices.model.currentText(), "test")
        panel.agent_choices.effort.buttons["low"].click()
        self.assertEqual(panel.spec("agent")["options"]["effort"], "low")
        self.assertFalse(self.cli("undo", saved["undo_id"], success=False)["ok"])
        other = self.cli("set", "desktop", "speed=1.25")
        self.assertEqual(panel.rate.slider.value(), 125)
        self.cli("undo", other["undo_id"])
        self.assertEqual(panel.rate.slider.value(), 115)
        self.assertEqual(panel.spec("agent")["options"]["effort"], "low")
        self.assertIsNone(panel.service.process)

    def test_file_picker_cannot_save_accidentally_pasted_bot_key(self):
        dialog = OptionsDialog(self.panel, "channel", "discord", {}, schema=config.fields("channel.discord"))
        self.addCleanup(dialog.close)
        dialog.fields["token_file"].setText("unexpected-literal")
        dialog.accept()
        self.assertNotEqual(dialog.result(), dialog.DialogCode.Accepted)
        self.assertIn("完整文件路径", dialog.hint.text())
        self.assertNotIn("unexpected-literal", dialog.hint.text())
        dialog.fields["token_file"].setText(str(self.root / "bot.env"))
        dialog.accept()
        self.assertEqual(dialog.result(), dialog.DialogCode.Accepted)

    def test_voice_check_reuses_the_panels_worker_without_opening_audio_output(self):
        p = self.panel
        self.cli("set", "engines", "tts=windows")
        p._request("load", kind="tts")
        deadline = time.monotonic() + 12
        while p.action:
            self.app.processEvents()
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.005)
        child = p.service.process
        self.assertIsNotNone(child)
        result = self.cli("verify", "tts")
        self.assertTrue(result["verification"]["reused"])
        self.assertGreater(result["verification"]["samples"], 0)
        self.assertFalse(result["saved"])
        self.assertIs(child, p.service.process)
        self.assertIsNone(p.action)
        self.assertFalse(self.host.pending)
        self.assertFalse(p.service._probes)

    def test_an_agent_can_enable_disable_and_undo_tts_without_changing_asr(self):
        self.cli("set", "engines", "asr=capswriter")
        enabled = self.cli("setup", "tts.windows")
        self.assertEqual(enabled["verification"]["engine"], "tts.windows")
        self.assertEqual(self.panel.tts.currentData(), "windows")
        disabled = self.cli("set", "engines", "tts=")
        self.assertFalse(self.panel.tts.currentData())
        self.assertEqual(self.panel.asr.currentData(), "capswriter")
        self.cli("undo", disabled["undo_id"])
        self.assertEqual(self.panel.tts.currentData(), "windows")
        self.cli("undo", enabled["undo_id"])
        self.assertFalse(self.panel.tts.currentData())
        self.assertEqual(self.panel.asr.currentData(), "capswriter")

    def test_edit_conflicts_and_in_progress_recording(self):
        dialog = OptionsDialog(self.panel, "tts", "breeze", {}, schema=config.fields("tts.breeze"))
        self.addCleanup(dialog.close)
        dialog.show()
        self.app.processEvents()
        change = request(self.prefs, {"tts.breeze": {"temperature": 0.81}})
        with self.assertRaisesRegex(ValueError, "编辑"):
            dispatch(self.prefs, change, self.panel)
        self.assertFalse(config.values(self.prefs, "tts.breeze"))
        dialog.reject()
        self.panel.dictation.sessions["fixture"] = object()
        try:
            result = dispatch(self.prefs, request(self.prefs, {"desktop": {"hold": True}}), self.panel)
            self.assertEqual(result["applied"], "after_dictation")
            self.assertFalse(self.panel.hold.isChecked())
        finally:
            self.panel.dictation.sessions.clear()
            self.panel.dictation.changed.emit()
        self.assertTrue(self.panel.hold.isChecked())

    def test_late_worker_snapshot_cannot_revert_cli_defaults_for_next_session(self):
        p = self.panel
        p.action = "live"
        cmd = {"agent.cli": {"model": "new", "effort": "high"}, "audio": {"threshold": 0.08},
               "desktop": {"barge": False}, "engines": {"asr": "omni_30b", "agent": "cli"}}
        dispatch(self.prefs, request(self.prefs, cmd), p)
        p._apply_spoken(dict(options=dict(agent={"name": "cli", "options": {"model": "previous"}},
                                          audio={"threshold": 0.03}, barge=True,
                                          asr={"name": "qwen3_asr", "options": {}})))
        self.assertEqual(p.asr.currentData(), "omni_30b")
        self.assertEqual(p.agent_choices.model.currentText(), "new")
        self.assertEqual(config.values(self.prefs, "audio")["threshold"], 0.08)
        self.assertFalse(p.barge.isChecked())
        p.action = None

    def test_unavailable_controller_and_pending_slider_do_not_destroy_local_edits(self):
        from voice.control import panel_controller
        other = QSettings(str(self.root / "other.ini"), QSettings.Format.IniFormat)
        with patch("voice.control.QLocalServer.listen", return_value=False):
            with panel_controller(other) as host:
                self.assertFalse(host.available)
                self.assertTrue(host.lock.isLocked())
        with patch("voice.control.lock_for", side_effect=OSError):
            with panel_controller(other) as host:
                self.assertIsNone(host)
        self.panel.volume.slider.setValue(90)
        with self.assertRaisesRegex(ValueError, "正在调整"):
            dispatch(self.prefs, request(self.prefs, {"desktop": {"volume": 110}}), self.panel)
        self.assertEqual(self.panel.volume.slider.value(), 90)

    def test_session_identity_is_not_reused_after_panel_restart(self):
        from test_sessions import state
        self.panel.service.bridge = 31
        self.panel._channel_event(state())
        current = self.cli("status")["sessions"]["channel"]
        self.panel.control_id = "another"
        with patch.object(self.panel.service, "bridge_control") as control:
            for command in ("effort=high", "effort=extreme", "provider=missing", "asr_engine=missing",
                            "profile_id=missing"):
                args = ("--scope", current["token"]) if command == "effort=high" else ()
                self.assertFalse(self.cli("session", "channel", command, *args, success=False)["ok"])
            control.assert_not_called()

    def test_muted_undo_and_redo_remain_revision_stable_on_a_live_panel(self):
        initial = self.cli("set", "desktop", "muted=true")
        self.assertTrue(self.panel.mute.isChecked())
        undo = self.cli("undo", initial["undo_id"])
        self.assertFalse(self.panel.mute.isChecked())
        self.assertFalse(self.prefs.contains("muted"))
        self.assertEqual(self.cli("get", "desktop", "muted")["revision"], undo["revision"])
        self.cli("undo", undo["undo_id"], "--if-revision", undo["revision"])
        self.assertTrue(self.panel.mute.isChecked())

    def test_settings_are_read_by_panel_and_recover_from_a_transient_sync_failure(self):
        from voice import config_store
        self.prefs.setValue("volume", 73)
        self.prefs.setValue("agent", "cli")
        with patch("voice.control.dispatch", wraps=dispatch) as broker:
            listed = self.cli("list")
            got = self.cli("get", "desktop", "volume")
            self.assertEqual([c.args[1]["action"] for c in broker.call_args_list], ["list", "get"])
        self.assertEqual(listed["selected"]["agent"], "cli")
        self.assertEqual(got["values"]["volume"], 73)
        self.assertEqual(got["revision"], listed["revision"])
        save = config_store._save
        initial = self.prefs
        fault = []

        def fail_once(settings, items):
            if not fault:
                fault.append(True)
                # Model QSettings' error status remaining set after a failed sync.
                initial.status = lambda: QSettings.Status.AccessError
                raise OSError("temporary")
            return save(settings, items)

        with patch("voice.config_store._save", side_effect=fail_once):
            self.assertFalse(self.cli("set", "desktop", "volume=50", success=False)["ok"])
        self.assertIsNot(self.host.settings, initial)
        self.assertIs(self.panel.settings, self.host.settings)
        self.assertEqual(self.cli("get", "desktop", "volume")["values"]["volume"], 73)
        self.assertTrue(self.cli("set", "desktop", "volume=54")["ok"])
        self.assertEqual(self.panel.volume.slider.value(), 54)

    def reject_next_change(self, key):
        original = self.panel.settings
        before = original.value(key)
        sync = original.sync

        def cannot_write():
            if original.value(key) != before:
                original.status = lambda: QSettings.Status.AccessError
                return
            sync()

        return patch.object(original, "sync", side_effect=cannot_write)

    def test_unsaved_extension_options_never_become_live_or_flush_on_retry(self):
        key = "options/extension/companion"
        self.prefs.setValue(key, json.dumps(dict(enabled=False)))
        self.prefs.sync()
        with (patch.object(self.panel, "_refresh_extensions") as refresh,
              patch("voice.desktop.OptionsDialog") as dialog,
              patch("voice.desktop.configuration.values", return_value={"enabled": False})):
            dialog.return_value.exec.return_value = True
            dialog.return_value.options.return_value = {"enabled": True}
            with self.reject_next_change(key):
                self.panel._extension_settings("companion")
            refresh.assert_not_called()
            self.assertIsNot(self.panel.settings, self.prefs)
            self.panel.settings.sync()
            self.assertEqual(json.loads(self.panel.settings.value(key)), {"enabled": False})
            self.panel._extension_settings("companion")
            refresh.assert_called_once()
        self.assertEqual(json.loads(self.panel.settings.value(key)), {"enabled": True})
        self.assertTrue(self.cli("list")["ok"])
        self.assertIs(self.panel.settings, self.host.settings)

    def test_snippet_and_channel_choice_can_retry_immediately_after_failed_sync(self):
        snippets = [dict(label="One", text="已重试")]
        with self.reject_next_change("snippets"):
            self.panel._save_snippets(snippets, "ok")
        self.assertFalse(self.panel._snippets)
        self.assertFalse(self.panel.settings.contains("snippets"))
        self.panel._save_snippets(snippets, "ok")
        self.assertEqual(self.panel._snippets, snippets)

        key = "options/channel/discord"
        snapshot = {"shared_models": True, "panel_provider": "codex"}
        self.panel._bridge_discord = snapshot.copy()
        self.panel.settings.setValue(key, json.dumps(snapshot))
        self.panel.settings.sync()
        update = {"panel_provider": "agy"}
        with self.reject_next_change(key):
            self.panel._remember_channel_choices(update)
        self.assertEqual(self.panel._bridge_discord, snapshot)
        self.assertEqual(json.loads(self.panel.settings.value(key)), snapshot)
        self.panel._remember_channel_choices(update)
        self.assertEqual(self.panel._bridge_discord, snapshot | update)
        self.assertEqual(json.loads(self.panel.settings.value(key)), snapshot | update)

    @unittest.skipUnless(sys.platform == "win32", "Exercise Windows file sharing semantics")
    def test_real_sharing_violation_does_not_apply_half_a_spoken_preset(self):
        panel = self.panel
        panel.settings.setValue("speed", 120)
        panel.settings.sync()
        path = Path(panel.settings.fileName())
        before = path.read_bytes()
        previous = panel.agent.currentData(), panel.barge.isChecked()
        event = dict(options=dict(agent=dict(name="cli", options=dict(provider="codex", model="test")),
                                  audio=dict(threshold=0.04), barge=not previous[1]))
        with path.open("rb"):  # Deny QSettings' atomic replacement of this test profile.
            panel._apply_spoken(event)
            self.assertIn("未能保存", panel.notice.text())
            self.assertEqual((panel.agent.currentData(), panel.barge.isChecked()), previous)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(panel.settings.allKeys(), ["speed"])
        self.app.processEvents()
        panel.settings.sync()
        self.assertEqual(path.read_bytes(), before)
        panel._apply_spoken(event)
        self.assertEqual(panel.agent.currentData(), "cli")
        self.assertEqual(panel.barge.isChecked(), not previous[1])
        self.assertEqual(cli_presets(panel.settings)["codex"]["model"], "test")
        self.assertEqual(self.cli("get", "audio", "threshold")["values"], {"threshold": 0.04})

    def test_load_and_preview_keep_previous_choices_when_persistence_fails(self):
        panel = self.panel
        previous = panel.asr.currentData()
        panel.action = "load"
        panel._loading_kind = "asr"
        panel._setup_options = {"model": "example"}
        with self.reject_next_change("asr"):
            panel._event(dict(id=1, event="done"))
        self.assertIn("未能保存", panel.notice.text())
        self.assertEqual(panel.asr.currentData(), previous)
        self.assertFalse(panel.settings.contains("options/asr/qwen3_asr"))
        self.assertEqual(panel._load_labels["asr"].text(), "按需加载")
        key = "options/tts/breeze"
        panel.action = "read"
        panel._preview = key, dict(temperature=0.73)
        with self.reject_next_change(key):
            panel._event(dict(id=2, event="done", text="朗读完成"))
        self.assertIn("无法保存音色", panel.notice.text())
        self.assertFalse(panel.settings.contains(key))
        self.assertIsNone(panel._preview)

    def test_reading_delete_confirmation_keeps_the_same_row_and_allows_unrelated_changes(self):
        from PySide6.QtWidgets import QMessageBox
        self.panel._save_snippets([dict(label="first", text="first"), dict(label="keep", text="other")], "")

        def nested(*unused):
            result = request(self.prefs, {"reading": {"snippets": [{"label": "new", "text": "new"}]}})
            with self.assertRaisesRegex(ValueError, "正在编辑"):
                dispatch(self.prefs, result, self.panel)
            dispatch(self.prefs, request(self.prefs, {"tts.breeze": {"top_k": 4}}), self.panel)
            return QMessageBox.StandardButton.Yes

        with patch.object(QMessageBox, "question", side_effect=nested):
            self.panel._delete_snippet(0)
        self.assertEqual(self.panel._snippets, [dict(label="keep", text="other")])
        self.assertEqual(config.values(self.prefs, "tts.breeze")["top_k"], 4)

    def test_recorded_channel_rejects_realtime_switches_but_allows_asr(self):
        from test_sessions import state

        self.panel.service.bridge = 31
        self.panel._channel_event(state(realtime=False))
        current = self.cli("status")["sessions"]["channel"]
        self.assertTrue(current["voice"])
        self.assertFalse(current["realtime"])
        with patch.object(self.panel.service, "bridge_control") as control:
            for change in ("barge=false", "outdoor_enabled=true"):
                result = self.cli("session", "channel", change, "--scope", current["token"], success=False)
                self.assertFalse(result["ok"])
            control.assert_not_called()
            self.assertTrue(self.cli("session", "channel", "asr_engine=omni_30b")["queued"])
            control.assert_called_once_with("adjust", scope=current["scope"], field="asr_engine", value="omni_30b")

    def test_live_updates_are_bound_to_the_session_seen_by_the_client(self):
        from test_sessions import state

        self.panel.service.bridge = 31
        self.panel._channel_event(state())
        current = self.cli("status")["sessions"]["channel"]
        with patch.object(self.panel.service, "bridge_control") as control:
            self.panel._channel_event(state(2, profile="two"))
            self.assertFalse(self.cli("session", "channel", "effort=high", "--scope", current["token"],
                                      success=False)["ok"])
            control.assert_not_called()
            self.assertTrue(self.cli("session", "channel", "effort=low")["queued"])
            control.assert_called_once_with("adjust", scope=state(2, profile="two")["scope"], field="effort", value="low")
