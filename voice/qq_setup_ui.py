"""QQ onboarding for the channel options dialog and an isolated local profile."""
import argparse
from io import BytesIO
import json
from math import ceil
from pathlib import Path
from queue import Empty
import uuid

from PySide6.QtCore import QSettings, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QPixmap
from PySide6.QtWidgets import QApplication, QDialog, QHBoxLayout, QLineEdit, QPushButton, QVBoxLayout, QWidget

from . import qq_setup
from .config_store import write_fields
from .configuration import validate_group
from .preferences import OptionsDialog, option_key
from .qq_credentials import Bot, local_path, read_secret, write_secret
from .widgets import STYLE, _button, _caption, _label, _row, apply_app_theme


def qr_pixmap(url, side=310, ratio=1.0):
    import segno

    qr = segno.make_qr(url, error="m")
    # Use whole physical pixels per module, including the four-module quiet zone.
    scale = int(side * ratio) // qr.symbol_size(border=4)[0]
    if scale < 1:
        raise ValueError
    image = BytesIO()
    qr.save(image, kind="png", scale=scale, border=4)
    pixmap = QPixmap()
    if not pixmap.loadFromData(image.getvalue(), "PNG"):
        raise ValueError
    pixmap.setDevicePixelRatio(ratio)
    return pixmap


def _explicit_buttons(dialog):
    # Neither Enter in a field nor a focus change may confirm or discard a binding.
    for button in dialog.findChildren(QPushButton):
        button.setAutoDefault(False)
        button.setDefault(False)


class SetupDialog(QDialog):
    def __init__(self, parent=None, *, standalone=False):
        super().__init__(parent)
        self.setWindowTitle("绑定 QQ 机器人")
        self.setMinimumWidth(410)
        self.binding = self.attempt = self.bot = None
        self.timer = QTimer(self, interval=80)
        self.timer.timeout.connect(self._drain)
        box = QVBoxLayout(self)
        box.setContentsMargins(20, 20, 20, 20)
        box.setSpacing(12)
        self.heading = _label("绑定本人 QQ 单聊", "title")
        self.guide = _caption("用本人手机 QQ 扫码，在腾讯页面选择或创建机器人。请勿分享二维码和配对码。")
        box.addWidget(self.heading)
        box.addWidget(self.guide)
        self.scan = _button("获取二维码", self._scan, "primary")
        self.manual = _button("导入已有机器人", self._manual)
        _row(box, self.scan, self.manual, expand=self.scan)
        self.form = QWidget()
        form = QVBoxLayout(self.form)
        form.setContentsMargins(0, 0, 0, 0)
        self.app_id = QLineEdit(placeholderText="机器人 AppID")
        self.secret = QLineEdit(placeholderText="AppSecret（仅在本机输入）")
        self.secret.setEchoMode(QLineEdit.EchoMode.Password)
        self.connect_bot = _button("开始私聊配对", self._connect)
        form.addWidget(self.app_id)
        form.addWidget(self.secret)
        form.addWidget(self.connect_bot)
        self.form.hide()
        box.addWidget(self.form)
        self.qr = _label()
        self.qr.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.qr.hide()
        box.addWidget(self.qr)
        self.code = _label("", "title")
        self.code.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.code.setAlignment(Qt.AlignmentFlag.AlignCenter)
        box.addWidget(self.code)
        self.status = _caption("已有机器人也可在 QQ 开放平台查看 AppID。导入时需用本人 QQ 私聊配对。")
        box.addWidget(self.status)
        self.portal = _button("打开 QQ 官方创建页", self._portal, "ghost")
        box.addWidget(self.portal)
        self.retry = _button("重新配对", self._retry)
        self.confirm = _button("确认本人并保存" if standalone else "确认本人并填入", self.accept, "primary")
        self.stop = _button("取消", self.reject, "ghost")
        _row(box, self.stop, self.retry, self.confirm, expand=self.confirm)
        self.retry.hide()
        self.confirm.setEnabled(False)
        _explicit_buttons(self)

    def _portal(self):
        if not QDesktopServices.openUrl(QUrl("https://q.qq.com/qqbot/openclaw/login.html")):
            self.status.setText("无法打开浏览器，请前往 QQ 开放平台 q.qq.com 创建机器人。")

    def _show_qr(self, url):
        frame = self.frameGeometry()
        area = self.screen().availableGeometry()
        self.status.setText("请用本人手机 QQ 扫码并确认，勿分享二维码。")
        for widget in (self.scan, self.manual, self.code):
            widget.hide()
        # Allow for the title bar even before the native frame margins are known.
        frame_height = max(40, frame.height() - self.height())
        available = area.height() - frame_height
        # Keep only one set of instructions on short screens.
        if available < 500:
            self.heading.hide()
            self.guide.hide()
        self.layout().activate()
        overhead = self.heightForWidth(self.width()) + self.layout().spacing()
        # Fractional screen scaling can round QLabel's pixmap bounds outwards.
        side = min(310, available - overhead - 2)
        pixmap = qr_pixmap(url, side, self.devicePixelRatioF())
        height = ceil(pixmap.deviceIndependentSize().height()) + 2
        self.qr.setPixmap(pixmap)
        self.qr.setMinimumHeight(height)
        self.qr.show()
        self.resize(self.width(), overhead + height)
        top = min(frame.top(), area.bottom() + 1 - self.height() - frame_height)
        self.move(frame.left(), max(area.top(), top))

    def _clear_qr(self):
        self.qr.hide()
        self.qr.clear()
        self.qr.setMinimumHeight(0)
        for widget in (self.heading, self.guide, self.scan, self.manual, self.code):
            widget.show()

    def _clear(self):
        self.timer.stop()
        if self.attempt:
            self.attempt.cancel()
        self.attempt = self.binding = self.bot = None
        self._clear_qr()
        self.code.clear()
        self.secret.clear()
        self.confirm.setEnabled(False)
        self.retry.hide()
        self.form.hide()

    def _manual(self):
        self._clear()
        self.form.show()
        self.status.setText("请使用当前机器人凭据。重置 AppSecret 会影响使用该机器人的其他设备。")
        self.app_id.setFocus()

    def _connect(self):
        try:
            bot = Bot(self.app_id.text().strip(), self.secret.text().strip())
        except ValueError as error:
            self.status.setText(str(error))
            return
        self._start(bot)

    def _scan(self):
        self._start(None)

    def _retry(self):
        self._start(self.bot)

    def _busy(self, busy):
        self.scan.setEnabled(not busy)
        self.manual.setEnabled(not busy)
        self.portal.setVisible(not busy)
        self.stop.setText("取消绑定" if busy else "取消")

    def _start(self, bot):
        self._clear()
        self.bot = bot
        self._busy(True)
        self.status.setText("正在连接机器人…" if bot else "正在向 QQ 开放平台申请二维码…")
        self.attempt = qq_setup.Attempt(bot)
        self.timer.start()

    def _drain(self):
        while self.attempt:
            try:
                kind, value = self.attempt.events.get_nowait()
            except Empty:
                return
            if kind == "qr":
                try:
                    self._show_qr(value)
                except Exception:
                    self._finish("本机二维码生成失败，请检查 Segno 和 Qt 安装，或手动导入。")
            elif kind == "pairing":
                self._clear_qr()
                self.bot = value
                self.status.setText("正在连接单聊，请等配对码出现后再发送。")
            elif kind == "code":
                self.code.setText(value)
                self.status.setText(f"3 分钟内，用本人 QQ 私聊机器人 {self.bot.app_id}，只发送上方配对码。")
            elif kind == "bound":
                self.binding = value
                self.bot = None
                self._finish(f"机器人 {value.bot.app_id} · 单聊 OpenID …{value.open_id[-8:]}\n"
                             "请确认刚才是你本人扫码或发送的配对码。保存后仅允许此人单聊。")
                self.confirm.setEnabled(True)
            else:
                self._finish(value)

    def _finish(self, text):
        self.timer.stop()
        self.attempt.cancel()
        self.attempt = None
        self._clear_qr()
        self.code.clear()
        self.status.setText(text)
        self._busy(False)
        self.retry.setVisible(self.bot is not None)
        self.scan.setText("重新扫码")

    def accept(self):
        if self.binding:
            super().accept()

    def done(self, result):
        binding = self.binding if result == QDialog.DialogCode.Accepted else None
        self._clear()
        self.binding = binding
        self.confirm.setEnabled(binding is not None)
        super().done(result)


def save_binding(settings, options, binding, store, *, select=False):
    """Write the checked reference and route together, preserving all other channel settings."""
    values = dict(mode="text", echo=False, default_profile="default")
    values.update(options)
    validate_group("channel.qq", values)
    if binding:
        directory = Path(settings.fileName()).parent
        path = (directory if select else directory / "QQ") / (uuid.uuid4().hex + ".dpapi")
        values.update(guild=binding.bot.app_id, user=binding.open_id, secret_file=str(path), channel="c2c")
        write_secret(path, binding)
    else:
        read_secret(values.get("secret_file"), values.get("guild"), values.get("user"))
    try:
        changes = {option_key("channel", "qq"): json.dumps(values, ensure_ascii=False)}
        if select:
            changes["channel"] = "qq"
        if not store(changes):
            raise OSError
    except Exception:
        if binding:
            path.unlink(missing_ok=True)
        raise


class QQOptions(OptionsDialog):
    """The regular schema owns preferences. Only the binding wizard can change the peer."""
    binding = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Leave room for voice options and a wrapped hint without resizing on mode changes.
        self.resize(self.width(), 360)

    def populate(self, fields):
        route = {"guild", "user", "channel", "secret_file"}
        super().populate([f for f in fields if f["key"] not in route])
        if "mode" in self.fields and "echo" in self.fields:
            self.fields["mode"].currentIndexChanged.connect(self._sync_echo)
            self._sync_echo()
        self.route = {k: self.saved[k] for k in route if k in self.saved}
        self.bind = _button("扫码绑定", lambda: self._bind(False), "primary")
        self.manual = _button("导入已有机器人…", lambda: self._bind(True))
        row = QHBoxLayout()
        row.addWidget(self.bind, 1)
        row.addWidget(self.manual)
        self.form.insertLayout(0, row)
        _explicit_buttons(self)
        suffix = str(self.route.get("user", ""))[-8:]
        self.hint.setText(f"当前机器人 {self.route['guild']} · 单聊 …{suffix}" if self.route.get("guild")
                          else "请先绑定本人 QQ。无需填写 OpenID。")

    def _sync_echo(self):
        self.fields["echo"].setVisible(self.values["mode"]() == "both")

    def _bind(self, manual):
        wizard = SetupDialog(self)
        if manual:
            wizard._manual()
        else:
            wizard._scan()
        if wizard.exec():
            self.binding = wizard.binding
            self.hint.setText(f"待保存 · 机器人 {self.binding.bot.app_id} · 本人单聊。点保存后生效。")
        wizard.binding = None
        wizard.deleteLater()

    def options(self):
        return {**self.route, **super().options()}


def edit(panel, saved):
    dialog = QQOptions(panel, "channel", "qq", saved)
    try:
        while dialog.exec():
            try:
                save_binding(panel.settings, dialog.options(), dialog.binding, panel._store)
                return True
            except ValueError as error:
                dialog.hint.setText(str(error))
            except OSError:
                dialog.hint.setText("未能保存 QQ 配置，请检查目录权限后重试。")
        return False
    finally:
        dialog.binding = None
        dialog.deleteLater()


def isolated(directory):
    directory = local_path(directory)
    if directory.exists() and any(directory.iterdir()):
        raise ValueError("请选择全新的本机绝对目录。")
    dialog = SetupDialog(standalone=True)
    while dialog.exec():
        try:
            if directory.exists() and any(directory.iterdir()):
                raise ValueError("目录已有文件，请改用全新目录。")
            settings = QSettings(str(directory / "Voice.ini"), QSettings.Format.IniFormat)
            settings.setFallbacksEnabled(False)

            def store(changes):
                write_fields(settings, changes)
                return True

            save_binding(settings, {}, dialog.binding, store, select=True)
            return 0
        except (ValueError, OSError):
            dialog.status.setText("无法保存，请检查本机目录是否为空且可写，再确认保存。")
    return 1


def main():
    parser = argparse.ArgumentParser(description="QQ 本机绑定，仅写入独立测试目录，不启动渠道。")
    parser.add_argument("--directory", required=True, type=Path)
    args = parser.parse_args()
    app = QApplication([])
    apply_app_theme(app)
    app.setStyleSheet(STYLE)
    try:
        return isolated(args.directory)
    except (ValueError, OSError):
        parser.error("请使用全新的本机绝对目录。")


if __name__ == "__main__":
    raise SystemExit(main())
