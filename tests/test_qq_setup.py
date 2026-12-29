"""Offline QQ setup, including the real Windows protection and offscreen Qt UI."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
from queue import SimpleQueue
import sys
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

os.environ["QT_QPA_PLATFORM"] = "offscreen"
from PySide6.QtCore import QRect, QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog

from voice import configuration, qq_setup, qq_setup_ui as ui
from voice.config_store import write_fields
from voice.qq_credentials import Binding, Bot, read_secret, write_secret


BOT = Bot("1001234", "LOCAL_TEST_SECRET")
OWNER = "Owner_X-12"
BOUND = Binding(BOT, OWNER)
KEY = "options/channel/qq"


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.settings = QSettings(str(self.root / "Voice.ini"), QSettings.Format.IniFormat)

    def store(self, items):
        write_fields(self.settings, items)
        return True

    def test_invalid_profile_cannot_create_or_replace_credentials(self):
        for name in ("x" * 257, "my\u200bchat"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                ui.save_binding(self.settings, dict(default_profile=name), BOUND, self.store)
        self.assertFalse(self.settings.contains(KEY))
        self.assertFalse(list(self.root.rglob("*.dpapi")))
        ui.save_binding(self.settings, dict(default_profile="x" * 256), BOUND, self.store)
        self.assertEqual(json.loads(self.settings.value(KEY))["default_profile"], "x" * 256)

    def test_settings_interface_checks_qq_profile_before_save(self):
        describe = Mock(return_value=[dict(key="default_profile", default="default")])
        with patch.object(configuration.plugins, "names", return_value=["qq"]):
            with self.assertRaises(ValueError):
                configuration.plan(self.settings, {"channel.qq": {"default_profile": "a\u200bb"}}, describe)
            changes = configuration.plan(self.settings, {"channel.qq": {"default_profile": "本人单聊"}}, describe)
        self.assertEqual(json.loads(changes[KEY]), {"default_profile": "本人单聊"})

    def test_dpapi_is_exclusive_and_checks_both_ids(self):
        path = self.root / "secret.dpapi"
        write_secret(path, BOUND)
        encrypted = path.read_bytes()
        self.assertNotIn(BOT.secret, repr(BOUND))
        self.assertNotIn(BOT.secret.encode(), encrypted)
        self.assertEqual(read_secret(str(path), BOT.app_id, OWNER), BOT.secret)
        with self.assertRaises(ValueError):
            write_secret(path, Binding(BOT, "different"))
        self.assertEqual(path.read_bytes(), encrypted)
        for args in ((str(path), "222", OWNER), (str(path), BOT.app_id, OWNER.lower()),
                     ("relative", BOT.app_id, OWNER), (r"\\invalid\share\file", BOT.app_id, OWNER)):
            with self.assertRaises(ValueError):
                read_secret(*args)
        path.write_bytes(BOT.secret.encode())
        with self.assertRaises(ValueError) as err:
            read_secret(str(path), BOT.app_id, OWNER)
        self.assertNotIn(BOT.secret, str(err.exception))

    def test_bad_formats_and_storage_failure(self):
        for arguments in (("0", "a"), ("1234\n", "b"), ("１２３", "c"), ("12", " "), ("12", "a\nb")):
            with self.assertRaises(ValueError):
                Bot(*arguments)
        for owner in (None, "", "a/b", "a b", "a" * 257):
            with self.assertRaises(ValueError):
                Binding(BOT, owner)
        path = self.root / "new.dpapi"
        with patch("voice.qq_credentials.read_secret", return_value="wrong"), self.assertRaises(ValueError):
            write_secret(path, BOUND)
        self.assertFalse(path.exists())

    def test_rebind_preserves_settings_and_invalidates_extension_consent(self):
        self.store({"options/channel/discord": '{"guild":"other"}', "channel": "discord"})
        ui.save_binding(self.settings, {"echo": True, "mode": "both", "default_profile": "test"}, BOUND, self.store)
        first = json.loads(self.settings.value(KEY))
        self.assertEqual(first["channel"], "c2c")
        self.assertEqual((first["guild"], first["user"]), (BOT.app_id, OWNER))
        self.assertTrue(Path(first["secret_file"]).is_absolute())
        self.store({"options/channel_access/qq": json.dumps(dict(
            auto_connect=True, extensions=configuration._channel_binding(self.settings, "qq")))})
        self.assertTrue(configuration.values(self.settings, "channel_access.qq")["extensions"])
        with self.assertRaises(OSError):
            ui.save_binding(self.settings, first, Binding(BOT, "other"), lambda _: False)
        self.assertEqual(list(self.root.rglob("*.dpapi")), [Path(first["secret_file"])])
        self.assertEqual(first, json.loads(self.settings.value(KEY)))
        ui.save_binding(self.settings, first, Binding(BOT, "other"), self.store)
        second = json.loads(self.settings.value(KEY))
        self.assertEqual(second["user"], "other")
        self.assertEqual((second["mode"], second["echo"], second["default_profile"]), ("both", True, "test"))
        self.assertEqual(configuration.values(self.settings, "channel_access.qq"),
                         dict(auto_connect=True, extensions=False))
        self.assertEqual(self.settings.value("options/channel/discord"), '{"guild":"other"}')
        self.assertEqual(self.settings.value("channel"), "discord")
        self.assertEqual(read_secret(first["secret_file"], BOT.app_id, OWNER), BOT.secret)
        self.assertNotIn(BOT.secret.encode(), Path(self.settings.fileName()).read_bytes())
        with self.assertRaises(ValueError):
            ui.save_binding(self.settings, dict(second, user=OWNER), None, self.store)


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.qq = Mock()
        self.qq.node_program.return_value = "node.exe"
        self.enterContext(patch.dict(sys.modules, {"voice.qq": self.qq}))

    async def test_private_pipe_and_no_second_pairing_for_verified_scanner(self):
        child = Mock()
        child.stdin.drain = AsyncMock()
        child.stdout.readline = AsyncMock(side_effect=[
            b'{"type":"qr","task_id":"offline&source=wrong"}\n',
            json.dumps(dict(type="bound", app_id=BOT.app_id, secret=BOT.secret, open_id=OWNER)).encode(),
        ])

        @asynccontextmanager
        async def process(args, cwd, env):
            self.assertTrue(args[1].endswith("qq_setup.cjs"))
            self.assertNotIn(BOT.secret, str((args, env)))
            self.assertNotIn("NODE_OPTIONS", env)
            yield child

        emit = Mock()
        with patch.object(qq_setup, "pipe_process", process):
            result = await qq_setup.authorize(None, emit, lambda: False)
        url = urlsplit(emit.call_args.args[1])
        self.assertEqual((url.scheme, url.netloc, url.path), ("https", "q.qq.com", "/qqbot/openclaw/connect.html"))
        self.assertEqual(parse_qs(url.query), dict(task_id=["offline&source=wrong"], source=["voice"], _wv=["2"]))
        self.assertEqual(result, BOUND)
        self.qq.pair.assert_not_called()

    async def test_missing_owner_and_manual_import_wait_for_ready_and_issue_new_codes(self):
        events = []
        codes = []

        async def pair(app_id, secret, code, *, cancelled, on_ready):
            self.assertEqual((app_id, secret), (BOT.app_id, BOT.secret))
            self.assertFalse(cancelled())
            self.assertRegex(code, r"^Voice-[a-f0-9]{16}$")
            self.assertEqual(events[-1], ("pairing", BOT))
            on_ready()
            self.assertEqual(events[-1], ("code", code))
            codes.append(code)
            return OWNER

        self.qq.pair = pair
        with patch.object(qq_setup, "scan", AsyncMock(return_value=(BOT, ""))) as scan:
            for initial in (None, BOT):
                result = await qq_setup.authorize(initial, lambda *event: events.append(event), lambda: False)
                self.assertEqual(result, BOUND)
            scan.assert_awaited_once()
        self.assertNotEqual(codes[0], codes[1])

    async def test_cancel_worker_cleans_up_pending_pair(self):
        ready, closed = threading.Event(), threading.Event()

        async def pair(*args, **kwargs):
            try:
                ready.set()
                await asyncio.Event().wait()
            finally:
                closed.set()

        self.qq.pair = pair
        attempt = qq_setup.Attempt(BOT)
        self.addCleanup(attempt.cancel)
        self.assertTrue(ready.wait(3))
        attempt.cancel()
        attempt.thread.join(3)
        self.assertTrue(closed.is_set())
        self.assertFalse(attempt.thread.is_alive())
        self.assertEqual(attempt.events.get_nowait(), ("pairing", BOT))
        self.assertTrue(attempt.events.empty())

    async def test_no_raw_exceptions_or_credentials_in_status(self):
        for error in (ValueError(BOT.secret), TimeoutError(BOT.secret), qq_setup.SetupError("二维码已过期")):
            with patch.object(qq_setup, "scan", AsyncMock(side_effect=error)):
                attempt = qq_setup.Attempt()
                attempt.thread.join(3)
                kind, message = attempt.events.get_nowait()
                self.assertEqual(kind, "error")
                self.assertNotIn(BOT.secret, message)


class UITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.attempt = self.enterContext(patch.object(qq_setup, "Attempt", side_effect=lambda bot: Mock(events=SimpleQueue())))
        self.dialog = ui.SetupDialog()
        self.addCleanup(self.dialog.close)

    def qq_options(self, saved):
        schema = [
            dict(key="mode", type="choice", choices=[("文字", "text"), ("文字与语音条", "both")], default="text"),
            dict(key="echo", type="bool", label="将语音转录同步到本人私聊", default=False),
            dict(key="default_profile", default="default"),
        ]
        dialog = ui.QQOptions(None, "channel", "qq", saved, schema=schema)
        self.addCleanup(dialog.close)
        dialog.show()
        self.app.processEvents()
        return dialog

    def test_echo_only_visible_for_voice_and_keeps_choice(self):
        dialog = self.qq_options({})
        mode, echo = dialog.fields["mode"], dialog.fields["echo"]
        self.assertFalse(echo.isVisible())
        mode.setCurrentIndex(mode.findData("both"))
        self.assertTrue(echo.isVisible())
        echo.click()
        mode.setCurrentIndex(mode.findData("text"))
        self.assertFalse(echo.isVisible())
        self.assertTrue(dialog.options()["echo"])
        restored_text = self.qq_options(dialog.options())
        self.assertFalse(restored_text.fields["echo"].isVisible())
        self.assertTrue(restored_text.options()["echo"])
        mode.setCurrentIndex(mode.findData("both"))
        self.assertTrue(echo.isChecked())
        restored = self.qq_options(dialog.options())
        self.assertTrue(restored.fields["echo"].isVisible())
        self.assertTrue(restored.fields["echo"].isChecked())

    def test_compact_options_wrap_hint_and_keep_manual_size(self):
        dialog = self.qq_options({"mode": "both"})
        self.assertLess(dialog.height(), 420)
        self.assertEqual(dialog.scroll.verticalScrollBar().maximum(), 0)
        dialog.hint.setText("请核对本机路径、Windows 账户、机器人和本人绑定，或重新扫码。" * 3)
        self.app.processEvents()
        self.assertGreaterEqual(dialog.hint.height(), dialog.hint.heightForWidth(dialog.hint.width()))
        self.assertTrue(dialog.save.isVisible())
        original = dialog.size()
        dialog.resize(dialog.width() + 50, dialog.height() + 100)
        resized = dialog.size()
        self.assertGreater(resized.height(), original.height())
        dialog.fields["mode"].setCurrentIndex(0)
        self.app.processEvents()
        self.assertEqual(dialog.size(), resized)

    def assert_enter_ignored(self, dialog, widget):
        widget.setFocus()
        self.app.processEvents()
        for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            QTest.keyClick(widget, key)
            self.assertTrue(dialog.isVisible())

    def test_portable_check_renders_offline_without_authorization(self):
        from tools.package_check import check_qq_setup

        with patch.object(ui, "qr_pixmap", wraps=ui.qr_pixmap) as render:
            check_qq_setup()
            self.assertEqual(urlsplit(render.call_args.args[0]).hostname, "example.invalid")
        self.attempt.assert_not_called()
        for name in ("segno", "win32crypt", "win32file"):
            with self.subTest(name=name), patch.dict(sys.modules, {name: None}), self.assertRaises(ImportError):
                check_qq_setup()
        with patch.object(ui, "qr_pixmap", return_value=ui.QPixmap()), self.assertRaises(RuntimeError):
            check_qq_setup()

    def test_enter_does_not_cancel_or_confirm_setup(self):
        d = self.dialog
        d.show()
        d.manual.click()
        d.app_id.setText(BOT.app_id)
        d.secret.setText(BOT.secret)
        self.assert_enter_ignored(d, d.secret)
        self.attempt.assert_not_called()
        d.connect_bot.click()
        d.attempt.events.put(("bound", BOUND))
        d._drain()
        self.assert_enter_ignored(d, d.stop)
        self.assert_enter_ignored(d, d.confirm)
        self.assertEqual(d.binding, BOUND)
        d.confirm.click()
        self.assertEqual(d.result(), QDialog.DialogCode.Accepted)

    def test_options_require_click_and_check_session_name_before_accepting(self):
        options = ui.QQOptions(None, "channel", "qq", {}, schema=[dict(key="default_profile")])
        self.addCleanup(options.close)
        options.binding = BOUND
        options.show()
        name = options.fields["default_profile"]
        self.assert_enter_ignored(options, name)
        self.assert_enter_ignored(options, options.save)
        with patch.object(ui.SetupDialog, "exec", return_value=0):
            self.assert_enter_ignored(options, options.bind)
        self.attempt.assert_not_called()
        for invalid in ("x" * 257, "my\u200bchat"):
            name.setText(invalid)
            options.save.click()
            self.assertTrue(options.isVisible())
            self.assertIn("名称", options.hint.text())
        name.setText("本人单聊")
        options.save.click()
        self.assertEqual(options.result(), QDialog.DialogCode.Accepted)

    def test_nonlocal_directory_rejected_before_filesystem_probe(self):
        with patch.object(Path, "exists") as exists, patch.object(Path, "iterdir") as listing, \
                patch("win32file.GetDriveType", return_value=4) as drive, patch.object(ui, "SetupDialog") as wizard:
            listing.return_value = ["occupied"]
            for path in (r"\\invalid\share\profile", r"\\?\UNC\invalid\share", r"relative", r"Z:\mapped"):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    ui.isolated(Path(path))
            exists.assert_not_called()
            listing.assert_not_called()
            drive.assert_called_once_with("Z:\\")
            wizard.assert_not_called()

    def test_qr_fits_with_quiet_zone_and_actions_on_short_screen(self):
        d = self.dialog
        d.show()
        self.app.processEvents()
        area = QRect(0, 0, 720, 420)
        d.move(100, 100)
        with patch.object(d, "screen") as screen:
            screen.return_value.availableGeometry.return_value = area
            for length in (32, 1024):
                with self.subTest(length=length):
                    d.scan.click()
                    url = "https://q.qq.com/qqbot/openclaw/connect.html?task_id=" + "x" * length
                    d.attempt.events.put(("qr", url))
                    d._drain()
                    self.app.processEvents()
                    pixmap = d.qr.pixmap()
                    self.assertTrue(d.qr.isVisible() and d.stop.isEnabled())
                    self.assertFalse(pixmap.isNull())
                    self.assertGreaterEqual(d.qr.contentsRect().height(), pixmap.deviceIndependentSize().height())
                    self.assertGreaterEqual(d.qr.contentsRect().width(), pixmap.deviceIndependentSize().width())
                    self.assertTrue(area.contains(d.frameGeometry()))
                    for button in (d.stop, d.confirm):
                        self.assertTrue(button.isVisible() and d.rect().contains(button.geometry()))
                        self.assertFalse(d.qr.geometry().intersects(button.geometry()))
                    d.attempt.events.put(("error", "二维码已过期"))
                    d._drain()
                    self.assertTrue(d.scan.isVisible() and d.scan.isEnabled())

    def test_qr_timeout_retry_confirm_and_cancel_stale_attempt(self):
        dialog = self.dialog
        self.attempt.assert_not_called()
        dialog.scan.click()
        first = dialog.attempt
        first.events.put(("qr", "https://q.qq.com/qqbot/openclaw/connect.html?task_id=offline&_wv=2"))
        dialog._drain()
        self.assertFalse(dialog.qr.pixmap().isNull())
        first.events.put(("error", "二维码已过期"))
        dialog._drain()
        self.assertTrue(dialog.qr.pixmap().isNull())
        self.assertIn("过期", dialog.status.text())
        dialog.scan.click()
        first.events.put(("bound", Binding(BOT, "late")))
        dialog._drain()
        self.assertFalse(dialog.confirm.isEnabled())
        dialog.attempt.events.put(("bound", BOUND))
        dialog._drain()
        self.assertTrue(dialog.confirm.isEnabled())
        self.assertNotIn(BOT.secret, dialog.status.text())
        dialog.confirm.click()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        self.assertEqual(dialog.binding, BOUND)

    def test_manual_error_pair_cancel(self):
        d = self.dialog
        d.manual.click()
        d.connect_bot.click()
        self.attempt.assert_not_called()
        d.app_id.setText(BOT.app_id)
        d.secret.setText(BOT.secret)
        d.connect_bot.click()
        self.attempt.assert_called_once_with(BOT)
        self.assertFalse(d.secret.text())
        d.attempt.events.put(("error", "配对失败"))
        d._drain()
        d.retry.click()
        attempt = d.attempt
        attempt.events.put(("code", "Voice-0000000000000000"))
        d._drain()
        self.assertTrue(d.code.text())
        d.stop.click()
        attempt.cancel.assert_called_once()
        self.assertFalse(d.code.text())
        self.assertFalse(d.timer.isActive())
        self.assertIsNone(d.binding)

    def test_options_click_stages_without_leaking_into_schema(self):
        options = ui.QQOptions(None, "channel", "qq", {}, schema=[
            dict(key=k, label=k) for k in ("guild", "user", "secret_file", "channel")
        ] + [dict(key="mode", default="text")])
        self.addCleanup(options.close)
        with patch.object(ui, "SetupDialog") as wizard:
            wizard.return_value.binding = BOUND
            wizard.return_value.exec.return_value = 1
            options.bind.click()
        self.assertEqual(options.binding, BOUND)
        self.assertEqual(options.options(), {"mode": "text"})
        self.assertIn("待保存", options.hint.text())

    def test_isolated_cancel_and_save(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(ui, "SetupDialog") as wizard:
            target = Path(folder) / "isolated"
            wizard.return_value.exec.side_effect = [0, 1, 0]
            self.assertEqual(ui.isolated(target), 1)
            self.assertFalse(target.exists())
            wizard.return_value.binding = BOUND
            self.assertEqual(ui.isolated(target), 0)
            settings = QSettings(str(target / "Voice.ini"), QSettings.Format.IniFormat)
            self.assertEqual(settings.value("channel"), "qq")
            values = json.loads(settings.value(KEY))
            self.assertEqual(values, dict(mode="text", default_profile="default", echo=False, channel="c2c",
                                          guild=BOT.app_id, user=OWNER, secret_file=values["secret_file"]))
            self.assertEqual(Path(values["secret_file"]).parent, target)
            self.assertEqual(read_secret(values["secret_file"], BOT.app_id, OWNER), BOT.secret)
            with self.assertRaises(ValueError):
                ui.isolated(target)
