"""Exercise both upgrade entry points without touching any real installation."""
import os
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from io import BytesIO
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox, QPushButton

from voice import settings_cli
from voice.upgrade_ui import UpgradeWindow


TARGET = Path("D:/测试 目录/Voice")
BACKUP = TARGET.with_name("Voice 备份")
ADDON = TARGET.with_name("新版 陪伴.voiceaddon")


def result(*, dry_run=True, missing=(), rollback=False):
    old, new = ("1.3.0", "1.2.0") if rollback else ("1.2.0", "1.3.0")
    return dict(target=str(TARGET), from_version=old, to_version=new, profile="default",
                plugins=["voice-ming-tiny", "voice-companion"], managed=True, dry_run=dry_run,
                backup="" if dry_run else str(BACKUP), settings_backup="" if dry_run else "设置备份.ini",
                missing=list(missing))


class UpgradeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.upgrade = Mock(return_value=result())
        self.enterContext(patch.dict(sys.modules, {"voice.upgrade": SimpleNamespace(run=self.upgrade)}))

    def cli(self, *args, success=True):
        output = BytesIO()
        with patch.dict(os.environ), patch.object(sys, "stdout", SimpleNamespace(buffer=output)), \
                patch.object(settings_cli.config, "user_settings") as settings:
            code = settings_cli.main(["upgrade", *map(str, args)])
        settings.assert_not_called()
        self.assertEqual(code, 0 if success else 1)
        data = json.loads(output.getvalue().decode("utf-8"))
        self.assertIs(data["ok"], success)
        return data

    def test_cli_forwards_target_options_and_utf8_json_without_opening_the_new_profile(self):
        self.upgrade.return_value = result(missing=[ADDON.name])
        data = self.cli(TARGET, "--dry-run")
        self.assertEqual(data, dict(ok=True, **self.upgrade.return_value))
        self.upgrade.assert_called_once_with(TARGET, companion=None, rollback=None, dry_run=True)
        self.upgrade.return_value = result(dry_run=False)
        self.assertEqual(self.cli(TARGET, "--companion", ADDON)["backup"], str(BACKUP))
        self.upgrade.assert_called_with(TARGET, companion=ADDON, rollback=None, dry_run=False)
        self.upgrade.return_value = result(rollback=True)
        self.assertTrue(self.cli(TARGET, "--rollback", BACKUP, "--dry-run")["dry_run"])
        self.upgrade.assert_called_with(TARGET, companion=None, rollback=BACKUP, dry_run=True)
        self.upgrade.return_value = result(rollback=True, dry_run=False)
        self.assertFalse(self.cli(TARGET, "--rollback", BACKUP)["dry_run"])
        self.upgrade.assert_called_with(TARGET, companion=None, rollback=BACKUP, dry_run=False)

    def test_cli_rejects_empty_paths_and_reports_backend_errors_as_json(self):
        for args in ((), ("",), (TARGET, "--rollback", "  "), (TARGET, "--companion")):
            with self.subTest(args=args):
                self.assertTrue(self.cli(*args, success=False)["error"])
        self.upgrade.assert_not_called()
        for error in (ValueError("不能升级自身"), OSError("目录不可写"), RuntimeError("请先退出 Voice")):
            self.upgrade.side_effect = error
            self.assertEqual(self.cli(TARGET, success=False), dict(ok=False, error=str(error)))

    def window(self):
        window = UpgradeWindow()
        self.addCleanup(window.close)
        window.show()
        self.app.processEvents()
        return window

    def finish(self, window):
        self.assertIsNotNone(window.worker)
        self.assertTrue(window.worker.wait(5000))
        self.app.processEvents()
        self.assertIsNone(window.worker)
        self.assertTrue(window.inputs.isEnabled())

    def choose(self, field, path):
        button = field.parentWidget().findChild(QPushButton)
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(path)):
            button.click()

    def answer(self, window, *, accept):
        captured = []

        def respond():
            dialog = self.app.activeModalWidget()
            captured.append((dialog.text(), dialog.defaultButton().text()))
            for button in dialog.buttons():
                if accept and dialog.buttonRole(button) == QMessageBox.ButtonRole.AcceptRole:
                    button.click()
                    return
            dialog.defaultButton().click()

        window.apply.click()
        self.assertIsNotNone(window.confirmation)
        self.assertIsNone(window.worker)
        respond()
        self.assertIsNone(window.confirmation)
        text, default = captured[0]
        self.assertEqual(default, "取消")
        self.assertIn(str(TARGET), text)
        self.assertIn("退出 Voice", text)
        return text

    def test_preflight_is_read_only_and_only_explicit_confirmation_can_write(self):
        window = self.window()
        self.assertFalse(window.check.isEnabled())
        self.assertFalse(window.apply.isEnabled())
        self.choose(window.target, TARGET)
        self.finish(window)
        self.upgrade.assert_called_once_with(TARGET, companion=None, rollback=None, dry_run=True)
        for item in ("1.2.0", "1.3.0", "default", "voice-ming-tiny", "voice-companion"):
            self.assertIn(item, window.report.toPlainText())
        self.assertTrue(window.apply.isEnabled())
        self.answer(window, accept=False)
        self.assertEqual(self.upgrade.call_count, 1)
        self.upgrade.return_value = result(dry_run=False)
        self.answer(window, accept=True)
        self.finish(window)
        self.upgrade.assert_called_with(TARGET, companion=None, rollback=None, dry_run=False)
        self.assertIn("原快捷方式", window.status.text())
        self.assertIn(str(BACKUP), window.report.toPlainText())
        self.assertIn("设置备份.ini", window.report.toPlainText())
        self.assertFalse(window.apply.isEnabled())
        window.mode.buttons["rollback"].click()
        self.assertEqual(window.backup.text(), str(BACKUP))
        window.target.setText("D:/另一份 Voice")
        self.assertFalse(window.backup.text())
        self.assertFalse(window.check.isEnabled())

    def test_missing_companion_requires_a_successful_recheck_and_is_tied_to_the_target(self):
        window = self.window()
        self.upgrade.side_effect = [result(missing=[ADDON.name]), ValueError("附件不匹配"),
                                    result(), result(dry_run=False)]
        self.choose(window.target, TARGET)
        self.finish(window)
        self.assertIn(ADDON.name, window.report.toPlainText())
        self.assertFalse(window.apply.isEnabled())
        self.assertTrue(window.companion.isVisible())
        browse = window.companion.parentWidget().findChild(QPushButton)
        with patch.object(QFileDialog, "getOpenFileName", return_value=("", "")) as picker:
            browse.click()
            self.assertIn("*.voiceaddon", picker.call_args.args[-1])
            self.assertEqual(self.upgrade.call_count, 1)
            picker.return_value = (str(ADDON), "")
            browse.click()
        self.finish(window)
        self.upgrade.assert_called_with(TARGET, companion=ADDON, rollback=None, dry_run=True)
        self.assertIn("附件不匹配", window.report.toPlainText())
        self.assertFalse(window.apply.isEnabled())
        window.check.click()
        self.finish(window)
        self.answer(window, accept=True)
        self.finish(window)
        self.upgrade.assert_called_with(TARGET, companion=ADDON, rollback=None, dry_run=False)
        window.target.setText("D:/另一份 Voice")
        self.assertFalse(window.companion.text())
        self.assertFalse(window.companion.isVisible())

    def test_rollback_needs_a_separate_preview_and_preserves_user_data(self):
        window = self.window()
        self.choose(window.target, TARGET)
        self.finish(window)
        window.mode.buttons["rollback"].click()
        self.assertFalse(window.apply.isEnabled())
        self.assertFalse(window.check.isEnabled())
        self.assertFalse(window.report.toPlainText())
        self.upgrade.return_value = result(rollback=True)
        self.choose(window.backup, BACKUP)
        self.finish(window)
        self.upgrade.assert_called_with(TARGET, companion=None, rollback=BACKUP, dry_run=True)
        self.upgrade.return_value = result(dry_run=False, rollback=True)
        text = self.answer(window, accept=True)
        self.finish(window)
        self.assertIn(str(BACKUP), text)
        self.assertIn("保留当前设置和用户数据", text)
        self.upgrade.assert_called_with(TARGET, companion=None, rollback=BACKUP, dry_run=False)
        self.assertIn("回退完成", window.status.text())

    def test_changed_input_invalidates_preview_even_during_confirmation(self):
        window = self.window()
        window.target.setText(f'"{TARGET}"')
        window.check.click()
        self.finish(window)
        self.upgrade.assert_called_once_with(TARGET, companion=None, rollback=None, dry_run=True)

        window.apply.click()
        dialog = window.confirmation
        self.assertIsNotNone(dialog)
        window.apply.click()
        self.assertIs(window.confirmation, dialog)
        window.target.setText("D:/另一份 Voice")
        next(b for b in dialog.buttons() if dialog.buttonRole(b) == QMessageBox.ButtonRole.AcceptRole).click()
        self.assertIsNone(window.confirmation)
        self.assertFalse(window.apply.isEnabled())
        self.assertFalse(window.report.toPlainText())
        self.assertEqual(self.upgrade.call_count, 1)

    def test_failed_recheck_disarms_a_previous_preview_and_can_be_retried(self):
        window = self.window()
        self.upgrade.side_effect = [
            result(), OSError("无法读取安装目录"), dict(result(), plugins=[], profile="work"),
        ]
        self.choose(window.target, TARGET)
        self.finish(window)
        self.assertTrue(window.apply.isEnabled())
        window.check.click()
        self.finish(window)
        self.assertFalse(window.apply.isEnabled())
        self.assertIn("无法读取安装目录", window.report.toPlainText())
        self.assertNotIn("voice-companion", window.report.toPlainText())
        window.check.click()
        self.finish(window)
        self.assertTrue(window.apply.isEnabled())
        self.assertIn("work", window.report.toPlainText())
        self.assertIn("无", window.report.toPlainText())
        self.assertTrue(all(call.kwargs["dry_run"] for call in self.upgrade.call_args_list))

    def test_busy_window_does_not_close_or_submit_twice_and_errors_require_rechecking(self):
        window = self.window()
        self.choose(window.target, TARGET)
        self.finish(window)
        gate = threading.Event()
        started = threading.Event()

        def slow(*args, **kwargs):
            started.set()
            gate.wait(5)
            raise RuntimeError("请先从托盘退出 Voice")

        self.upgrade.side_effect = slow
        self.answer(window, accept=True)
        try:
            self.assertTrue(started.wait(3))
            self.assertFalse(window.close())
            self.assertTrue(window.isVisible())
            self.assertFalse(window.inputs.isEnabled())
            self.assertTrue(window.progress.isVisible())
            window.apply.click()
            window.check.click()
            self.assertEqual(self.upgrade.call_count, 2)
        finally:
            gate.set()
            self.finish(window)
        self.assertIn("请先从托盘退出 Voice", window.report.toPlainText())
        self.assertIn("升级失败", window.status.text())
        self.assertTrue(window.check.isEnabled())
        self.assertFalse(window.apply.isEnabled())
        self.assertTrue(window.close())
