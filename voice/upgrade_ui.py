"""Upgrade an existing Voice installation from a separate, freshly unpacked copy."""
from pathlib import Path
import sys

from PySide6.QtCore import QThread, Qt
from PySide6.QtWidgets import (
    QApplication, QFileDialog, QLineEdit, QMessageBox, QPlainTextEdit, QProgressBar, QVBoxLayout, QWidget,
)

from .widgets import STYLE, _Segmented, _button, _caption, _label, _row, apply_app_theme, make_icon


class _Task(QThread):
    def __init__(self, parent, paths, dry_run):
        super().__init__(parent)
        self.paths = paths
        self.dry_run = dry_run
        self.result = None
        self.error = ""

    def run(self):
        try:
            from .upgrade import run

            target, companion, rollback = self.paths
            self.result = run(target, companion=companion, rollback=rollback, dry_run=self.dry_run)
        except Exception as error:
            self.error = str(error) or type(error).__name__


def _path(field):
    text = field.text().strip()
    if text.startswith('"') and text.endswith('"'):
        text = text[1:-1]
    return Path(text) if text.strip() else None


class UpgradeWindow(QWidget):
    def __init__(self):
        super().__init__(objectName="central")
        self.setWindowTitle("Voice · 升级与回退")
        self.setWindowIcon(make_icon())
        self.setMinimumWidth(440)
        self.resize(600, 425)
        self.worker = self.preview = self.confirmation = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(12)
        self.inputs = QWidget()
        form = QVBoxLayout(self.inputs)
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(12)
        layout.addWidget(self.inputs)
        self.rolling_back = None
        self.mode = _Segmented([("upgrade", "升级 Voice"), ("rollback", "回退程序")], self._set_mode)
        form.addWidget(self.mode.widget)
        self.guide = _caption()
        form.addWidget(self.guide)

        def field(title, hint):
            row = QWidget()
            edit = QLineEdit(placeholderText=hint)
            edit.setAccessibleName(title)
            choose = _button("选择…", lambda: self._choose(edit))
            choose.setAccessibleName("选择" + title)
            box = QVBoxLayout(row)
            box.setContentsMargins(0, 0, 0, 0)
            _row(box, _label(title, "rowTitle"), edit, choose, expand=edit)
            form.addWidget(row)
            edit.textChanged.connect(self._changed)
            edit.returnPressed.connect(self._check)
            return edit

        self.target = field("安装目录", "原来使用的 Voice 目录（含 Voice.exe）")
        self.backup = field("程序备份", "上次升级保存的程序目录")
        self.companion = field("陪伴扩展", "与新版配套的 .voiceaddon 文件")
        self.target.textChanged.connect(self._target_changed)
        self.report = QPlainTextEdit(readOnly=True)
        self.report.setAccessibleName("预检和操作结果")
        self.report.setPlaceholderText("预检会显示版本、配置和插件。预检期间可以继续使用 Voice。")
        layout.addWidget(self.report, 1)
        self.progress = QProgressBar(minimum=0, maximum=0, textVisible=False)
        self.progress.setFixedHeight(6)
        self.progress.hide()
        layout.addWidget(self.progress)
        self.status = _caption()
        layout.addWidget(self.status)
        self.check = _button("预检", self._check)
        self.apply = _button("", self._apply, "primary")
        _row(layout, self.check, self.apply, expand=self.apply)
        self._set_mode("upgrade")

    def _set_mode(self, mode):
        rolling_back = mode == "rollback"
        if self.rolling_back == rolling_back:
            return
        self.mode.update(mode)
        self.rolling_back = rolling_back
        self.operation = "回退" if self.rolling_back else "升级"
        self.guide.setText(
            "选择当前安装目录和上次的程序备份。只回退程序，保留之后的设置和用户数据。"
            if self.rolling_back else
            "请从单独解压的新版目录运行本工具。升级后沿用原配置和快捷方式，并保留旧程序。")
        self.backup.parentWidget().setVisible(self.rolling_back)
        self.companion.parentWidget().setVisible(not self.rolling_back and bool(self.companion.text()))
        self.apply.setText("开始" + self.operation + "…")
        self._changed()

    def _target_changed(self):
        self.backup.clear()
        self.companion.clear()
        self.companion.parentWidget().hide()

    def _paths(self):
        return (_path(self.target), None if self.rolling_back else _path(self.companion),
                _path(self.backup) if self.rolling_back else None)

    def _changed(self):
        self.preview = None
        self.report.clear()
        self.apply.setEnabled(False)
        target, _, backup = self._paths()
        self.backup.parentWidget().setEnabled(bool(target))
        ready = bool(target and (not self.rolling_back or backup))
        self.check.setEnabled(not self.worker and ready)
        self.status.setText("点击「预检」核对所选目录。" if ready else
                            "请选择程序备份目录。" if target else "请选择原安装目录。")

    def _choose(self, field):
        start = field.text()
        if field is self.companion:
            path, _ = QFileDialog.getOpenFileName(self, "选择新版陪伴扩展", start, "陪伴扩展 (*.voiceaddon)")
        else:
            title = "选择原安装目录（含 Voice.exe）" if field is self.target else "选择上次的程序备份目录"
            target = _path(self.target)
            if field is self.backup and not start and target:
                start = str(target.parent)
            path = QFileDialog.getExistingDirectory(self, title, start)
        if path:
            field.setText(str(Path(path)))
            self._check()

    def _check(self):
        if self.check.isEnabled():
            self._start(dry_run=True)

    def _apply(self):
        plan = self.preview
        if plan and self.confirmation is None:
            self._confirm(plan)

    def _confirm(self, plan):
        dialog = QMessageBox(self)
        dialog.setWindowTitle("确认" + self.operation)
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        action = f"将 Voice 从 {plan['from_version']} {self.operation}到 {plan['to_version']}？"
        paths = f"安装目录　{plan['target']}"
        if self.rolling_back:
            paths += f"\n程序备份　{_path(self.backup)}"
            effect = "只回退程序，保留当前设置和用户数据。"
        else:
            effect = "将保留旧程序，继续使用原配置和快捷方式。"
        dialog.setText(f"{action}\n{paths}\n\n{effect}\n请先保存录音和草稿，再从托盘选择「退出 Voice」。")
        cancel = dialog.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        confirm = dialog.addButton("确认" + self.operation, QMessageBox.ButtonRole.AcceptRole)
        dialog.setDefaultButton(cancel)
        self.confirmation = dialog

        def decided():
            self.confirmation = None
            accepted = dialog.clickedButton() == confirm
            dialog.deleteLater()
            if accepted and self.preview is plan:
                self._start(dry_run=False)

        # Keep a single Qt event loop. A nested exec() can process deferred
        # deletion of unrelated widgets in the middle of a button handler.
        dialog.finished.connect(decided)
        dialog.open()

    def _start(self, *, dry_run):
        if self.worker:
            return
        self.worker = _Task(self, self._paths(), dry_run)
        self.worker.finished.connect(self._finished)
        self.preview = None
        self.inputs.setEnabled(False)
        self.check.setEnabled(False)
        self.apply.setEnabled(False)
        self.progress.show()
        action = "预检" if dry_run else self.operation
        self.status.setText(f"正在{action}，请等待完成后再关闭窗口…")
        self.worker.start()

    def _finished(self):
        worker, self.worker = self.worker, None
        worker.deleteLater()
        self.inputs.setEnabled(True)
        self.progress.hide()
        self._changed()
        if worker.paths != self._paths():
            return
        if worker.error:
            action = "预检" if worker.dry_run else self.operation
            self.status.setText(f"{action}失败。请按提示处理后重新预检。")
            self.report.setPlainText(worker.error)
            return
        result = worker.result
        lines = [f"版本　{result['from_version']} → {result['to_version']}",
                 f"配置　{result['profile']}",
                 "插件　" + ("、".join(result["plugins"]) or "无")]
        if result["missing"]:
            lines.extend(["", "缺少以下文件", *result["missing"]])
            if not self.rolling_back and any(".voiceaddon" in name.lower() for name in result["missing"]):
                self.companion.parentWidget().show()
                self.status.setText("请选择与新版配套的陪伴扩展文件，再预检。")
            else:
                self.status.setText("请补齐缺少的文件后重新预检。")
        elif worker.dry_run:
            self.preview = result
            self.apply.setEnabled(True)
            self.status.setText(f"预检通过。{self.operation}前，请从托盘选择「退出 Voice」。")
        else:
            if not self.rolling_back:
                self.backup.setText(result["backup"])
            lines.extend(["", "程序备份　" + result["backup"]])
            if result["settings_backup"]:
                lines.append("设置备份　" + result["settings_backup"])
            self.status.setText(f"{self.operation}完成。请用原快捷方式或原目录中的 Voice.exe 启动。")
        self.report.setPlainText("\n".join(lines))

    def closeEvent(self, event):
        if self.worker:
            event.ignore()
        else:
            if self.confirmation:
                self.confirmation.reject()
            super().closeEvent(event)


def upgrade_window(app):
    apply_app_theme(app)
    app.setStyleSheet(STYLE)
    return UpgradeWindow()


def main():
    app = QApplication(sys.argv)
    window = upgrade_window(app)
    window.show()
    try:
        return app.exec()
    finally:
        if window.worker:
            window.worker.wait()


if __name__ == "__main__":
    raise SystemExit(main())
