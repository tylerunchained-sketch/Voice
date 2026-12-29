"""Exercise the updater with small synthetic installs, never the user's package."""
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from voice import upgrade


def install(folder, version):
    folder.mkdir()
    rows = []
    for name in sorted(upgrade._REQUIRED):
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if name == "THIRD_PARTY.json":
            data = json.dumps({"Voice": {"version": version}}).encode()
        elif name == "runtime/python315._pth":
            data = upgrade.plugins.manifest().encode()
        else:
            data = (name + version).encode()
        path.write_bytes(data)
        rows.append(f"{hashlib.sha256(data).hexdigest()}  {name}\n")
    (folder / "SHA256SUMS").write_text("".join(rows), encoding="utf-8")
    return folder


def plugin(app, name):
    key = "a" * 32
    site = app / "extensions" / key
    meta = site / f"{name}-1.dist-info"
    meta.mkdir(parents=True)
    (meta / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: 1\n", encoding="utf-8")
    (meta / "entry_points.txt").write_text("[voice.v1.agent]\nmock = never_load:example\n", encoding="utf-8")
    upgrade.plugins.Registry(app).path.write_text(upgrade.plugins.manifest([key]), encoding="utf-8")
    return site


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.target = install(self.root / "语音 安装", "1.2.0")
        self.source = install(self.root / "新版", "1.3.0")
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": str(self.root)}))
        self.exclusive = upgrade._exclusive
        self.enterContext(patch.object(upgrade, "_exclusive", return_value=nullcontext()))
        self.smoke = self.enterContext(patch.object(upgrade, "_smoke"))
        (self.target / "Voice.profile").write_bytes(b"\xef\xbb\xbfpersonal\n")
        self.ini = self.root / "VoiceFramework/Profiles/Voice-personal.ini"
        self.ini.parent.mkdir(parents=True)
        self.ini.write_bytes(b"[General]\ncustom=unknown\n")

    def run_update(self, *, dry_run=False, rollback=None, companion=None):
        return upgrade._run(self.source, self.target, dry_run=dry_run, rollback=rollback, companion=companion)

    def test_upgrade_and_rollback_keep_live_changes_and_backups(self):
        extra = self.target / "runtime/Lib/site-packages/comtypes/gen/__init__.py"
        extra.parent.mkdir(parents=True)
        extra.write_bytes(b"# Generated code")
        site = plugin(self.target, "demo")
        (site / "user-file").write_bytes(b"keep")
        original = self.ini.read_bytes()
        before = set(self.root.rglob("*"))
        plan = self.run_update(dry_run=True)
        self.assertEqual(before, set(self.root.rglob("*")))
        self.assertEqual(plan["plugins"], ["demo"])
        self.assertEqual(plan["profile"], "personal")
        self.assertFalse(plan["managed"])
        self.smoke.assert_not_called()
        result = self.run_update()
        self.assertEqual(self.ini.read_bytes(), original)
        self.assertEqual(Path(result["settings_backup"]).read_bytes(), original)
        self.assertEqual(upgrade._version(self.target), "1.3.0")
        self.assertEqual((site / "user-file").read_bytes(), b"keep")
        self.assertEqual((self.target / "Voice.profile").read_bytes(), b"\xef\xbb\xbfpersonal\n")
        self.ini.write_bytes(b"[General]\nlater=edit\n")
        back = self.run_update(rollback=result["backup"])
        self.assertEqual(upgrade._version(self.target), "1.2.0")
        self.assertEqual(upgrade._version(Path(back["backup"])), "1.3.0")
        self.assertEqual(self.ini.read_bytes(), b"[General]\nlater=edit\n")
        self.assertEqual(Path(back["settings_backup"]).read_bytes(), self.ini.read_bytes())

    def test_managed_profile_keeps_parent_directory(self):
        (self.target / "Voice.home").write_bytes(b"parent-v1\n")
        private = self.root / "Profiles/Voice-personal.ini"
        private.parent.mkdir()
        private.write_bytes(b"[General]\ncustom=managed\n")
        result = self.run_update()
        self.assertTrue(result["managed"])
        self.assertEqual(Path(result["settings_backup"]).read_bytes(), private.read_bytes())
        self.assertTrue((self.target / "Voice.home").is_file())
        self.assertEqual(self.ini.read_bytes(), b"[General]\ncustom=unknown\n")

    def test_managed_unnamed_profile_and_invalid_marker(self):
        (self.target / "Voice.profile").unlink()
        marker = self.target / "Voice.home"
        marker.write_text("parent-v1", encoding="utf-8")
        private = self.root / "Profiles/Voice.ini"
        private.parent.mkdir()
        private.write_bytes(b"[General]\ncustom=managed\n")
        result = self.run_update()
        self.assertTrue(result["managed"])
        self.assertEqual(result["profile"], "default")
        self.assertEqual(Path(result["settings_backup"]).read_bytes(), private.read_bytes())
        marker.write_bytes(b"../escape")
        with self.assertRaisesRegex(ValueError, "Voice.home"):
            self.run_update(dry_run=True)

    def test_dont_interrupt_a_running_desktop_or_switch_during_a_config_write(self):
        from voice import win_process
        from uuid import uuid4
        from PySide6.QtCore import QSettings
        profile = upgrade._profile(self.target)
        lock = upgrade.lock_for(QSettings(str(self.ini), QSettings.Format.IniFormat))
        with patch.object(win_process, "MUTEX_NAME", "VoiceUpgradeTest_" + uuid4().hex), \
                patch.object(win_process, "RAISE_EVENT_NAME", "VoiceUpgradeTest_" + uuid4().hex):
            with win_process.SingleInstance.for_profile(profile.name) as app:
                with self.assertRaisesRegex(RuntimeError, "退出 Voice"):
                    with self.exclusive(profile):
                        self.fail("live installation was not protected")
                self.assertFalse(app.take_raise_request())
            self.assertTrue(lock.tryLock(0))
            try:
                with self.assertRaisesRegex(RuntimeError, "配置正在使用"):
                    with self.exclusive(profile):
                        self.fail("concurrent writer was not protected")
            finally:
                lock.unlock()

    def test_unconfigured_profile_is_not_replaced_by_a_named_profile(self):
        (self.target / "Voice.profile").unlink()
        plan = self.run_update(dry_run=True)
        self.assertEqual(plan["profile"], "default")
        self.assertFalse(plan["managed"])
        (self.source / "Voice.profile").write_bytes(b"wrong")
        with self.assertRaises(ValueError):
            self.run_update()

    def test_no_switch_when_new_payload_corrupt_or_profile_invalid(self):
        (self.source / "Voice.exe").write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "校验失败"):
            self.run_update()
        self.assertEqual(upgrade._version(self.target), "1.2.0")
        (self.target / "Voice.profile").write_bytes(b"../other")
        with self.assertRaisesRegex(ValueError, "profile"):
            self.run_update()

    def test_missing_or_wrong_companion_stops_before_install(self):
        plugin(self.target, "voice_companion")
        catalog = self.source / "addons/catalog.json"
        catalog.parent.mkdir()
        catalog.write_text(json.dumps({"companion": {"version": "0.5.0", "sha256": "a"*64}}))
        plan = self.run_update(dry_run=True)
        self.assertIn("Voice-Companion-0.5.0", plan["missing"][0])
        with self.assertRaisesRegex(ValueError, "下载"):
            self.run_update()
        fake = self.root / "bad.voiceaddon"
        fake.write_bytes(b"bad")
        with self.assertRaisesRegex(ValueError, "不匹配"):
            self.run_update(companion=fake)
        self.assertEqual(upgrade._version(self.target), "1.2.0")

    def test_bad_automatic_addon_can_be_replaced_from_the_picker(self):
        plugin(self.target, "voice_companion")
        payload = b"matching offline attachment"
        digest = hashlib.sha256(payload).hexdigest()
        catalog = self.source / "addons/catalog.json"
        catalog.parent.mkdir()
        catalog.write_text(json.dumps({"companion": {"version": "0.5.0", "sha256": digest}}))
        name = self.run_update(dry_run=True)["missing"][0]
        (self.root / name).write_bytes(b"download interrupted")
        self.assertEqual(self.run_update(dry_run=True)["missing"], [name])
        alternate = self.root / "download (1).voiceaddon"
        alternate.write_bytes(payload)
        self.assertEqual(self.run_update(dry_run=True, companion=alternate)["missing"], [])
        with self.assertRaisesRegex(ValueError, "不匹配"):
            self.run_update(dry_run=True, companion=self.root / name)

    def test_sibling_path_and_case_insensitive_rollback_on_windows(self):
        from contextlib import chdir
        self.target = self.target.rename(self.root / "Voice")
        backup = Path(self.run_update()["backup"])
        with chdir(self.source):
            self.assertEqual(upgrade._local(Path("../Voice")), self.root / "Voice")
            self.target = Path("../voice") if os.name == "nt" else Path("../Voice")
            result = self.run_update(dry_run=True, rollback=backup)
            self.assertEqual(result["to_version"], "1.2.0")

    def test_transient_windows_lock_retries_on_switch_and_recovery(self):
        candidate = self.root / "ready"
        backup = self.root / "backup"
        candidate.mkdir()
        rename = Path.rename
        blocked = {self.target, candidate}

        def delayed(folder, target):
            if folder in blocked:
                blocked.remove(folder)
                raise PermissionError("scanner holds directory")
            return rename(folder, target)

        with patch.object(Path, "rename", delayed):
            upgrade._swap(self.target, candidate, backup)
            self.assertTrue((backup / "Voice.exe").is_file())
            blocked.add(candidate)
            with self.assertRaises(FileNotFoundError):
                upgrade._swap(self.target, self.root / "gone", candidate)
            self.assertTrue(self.target.is_dir())
            self.assertFalse(blocked)

    def test_check_or_plugin_failure_leaves_previous_install_untouched(self):
        self.smoke.side_effect = RuntimeError("check failed")
        with self.assertRaisesRegex(RuntimeError, "check failed"):
            self.run_update()
        self.smoke.side_effect = None
        with patch.object(upgrade, "_install_plugins", side_effect=OSError("offline")):
            with self.assertRaisesRegex(OSError, "offline"):
                self.run_update()
        self.assertEqual(upgrade._version(self.target), "1.2.0")
        self.assertFalse(list(self.root.glob("*.previous-*")))

    def test_failed_activation_recovers_original_directory(self):
        with self.assertRaises(OSError):
            upgrade._swap(self.target, self.root / "missing", self.root / "backup")
        self.assertEqual(upgrade._version(self.target), "1.2.0")
        self.assertFalse((self.root / "backup").exists())

    def test_reject_overlap_unknown_user_data_and_cross_profile_rollback(self):
        with self.assertRaisesRegex(ValueError, "重叠"):
            upgrade._run(self.target, self.target, companion=None, rollback=None, dry_run=False)
        extra = self.target / "personal.data"
        extra.write_bytes(b"never lose me")
        with self.assertRaisesRegex(ValueError, "额外文件"):
            self.run_update()
        self.assertEqual(extra.read_bytes(), b"never lose me")
        extra.unlink()
        with self.assertRaisesRegex(ValueError, "备份目录"):
            self.run_update(rollback=self.source)
        backup = Path(self.run_update()["backup"])
        (backup / "Voice.profile").write_bytes(b"someone-else")
        with self.assertRaisesRegex(ValueError, "不一致"):
            self.run_update(rollback=backup)

    def test_older_download_or_concurrent_edit_is_not_applied(self):
        with self.assertRaisesRegex(ValueError, "更低"):
            upgrade._run(self.target, self.source, companion=None, rollback=None, dry_run=True)
        self.smoke.side_effect = lambda *_: (self.target / "Voice.profile").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "发生变化"):
            self.run_update()
        self.assertEqual(upgrade._version(self.target), "1.2.0")
