"""Configure the optional Companion reader without opening the user's workspace."""
import json
from pathlib import Path

from PySide6.QtCore import QProcess, Qt
from PySide6.QtWidgets import QComboBox, QDialog, QFileDialog, QLineEdit, QListWidget, QVBoxLayout

from .service import interpreter, isolate_access
from .widgets import _button, _caption, _label, _row


class FilmLibrary(QDialog):
    def __init__(self, parent, options):
        super().__init__(parent)
        self.setWindowTitle("Voice · Afterimage")
        self.setMinimumWidth(460)
        self.changes = {}
        self.linked = options.get("afterimage", False)
        self.child = None
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.addWidget(_label("影视记忆", "title"))
        layout.addWidget(_caption("日常和读书对话可按你在聊天里说的进度，向当前模型提供相关字幕、描述和画面。"
                                   "不会自动发送原图到频道。请只选择可信程序。"))
        if not options.get("enabled"):
            layout.addWidget(_caption("接入时也会启用陪伴扩展，沿用它的其他设置。"))
        layout.addWidget(_label("Afterimage 程序", "headline"))
        self.program = QComboBox(editable=True)
        self.program.setEditText(options.get("afterimage_program", ""))
        self.browse = _button("选择程序", self.choose, "ghost")
        _row(layout, self.program, self.browse, expand=self.program)
        self.home = QLineEdit(options.get("afterimage_home", ""), placeholderText="留空使用默认资料库")
        self.browse_home = _button("选择资料库", self.folder, "ghost")
        _row(layout, self.home, self.browse_home, expand=self.home)
        self.status = _caption()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        self.titles = QListWidget()
        self.titles.setMinimumHeight(145)
        layout.addWidget(self.titles)
        self.refresh = _button("查看作品", lambda: self.run("works"), "ghost")
        self.save = _button("更新接入" if self.linked else "接入 Afterimage", lambda: self.run("save"))
        self.detach = _button("断开", self.unlink, "ghost")
        self.detach.setVisible(self.linked)
        _row(layout, self.refresh, self.detach, self.save)
        _row(layout, _button("关闭", self.reject, "ghost"))
        self.program.currentTextChanged.connect(self.edited)
        self.home.textChanged.connect(self.edited)
        self.run("detect")

    def edited(self):
        self.titles.clear()
        self.status.setText("请查看作品，确认程序和资料库。")

    def choose(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择 Afterimage", "", "Afterimage (Afterimage-CLI.exe Afterimage.cmd)")
        if path:
            self.program.setEditText(str(Path(path)))

    def folder(self):
        folder = QFileDialog.getExistingDirectory(self, "选择含 catalog.sqlite3 的资料库")
        if folder:
            self.home.setText(str(Path(folder)))

    def unlink(self):
        self.changes = {"afterimage": False}
        self.accept()

    def run(self, mode):
        if self.child:
            return
        program, home = self.program.currentText().strip(), self.home.text().strip()
        if mode != "detect" and not program:
            self.choose()
            program = self.program.currentText().strip()
            if not program:
                return
        self.titles.clear()
        self.status.setText("正在查找安装位置…" if mode == "detect" else "正在读取作品列表…")
        child = self.child = QProcess(self)
        isolate_access(child)
        controls = (self.program, self.home, self.browse, self.browse_home, self.save, self.refresh)
        for control in controls:
            control.setEnabled(False)
        request = dict(action="detect" if mode == "detect" else "works", program=program, home=home)

        def finish():
            if self.child is not child:
                return
            self.child = None
            for control in controls:
                control.setEnabled(True)
            child.deleteLater()
            try:
                reply = json.loads(bytes(child.readAllStandardOutput()))
                if not reply.get("ok"):
                    self.status.setText(reply["error"])
                    return
                result = reply["result"]
                if mode == "detect":
                    paths = list(dict.fromkeys(p for p in [program, *result["candidates"]] if p))
                    self.program.addItems(paths)
                    if paths:
                        self.program.setCurrentIndex(0)
                        self.program.setEditText(paths[0])
                    if self.linked and program:
                        self.run("works")
                    else:
                        self.status.setText("确认位置后点击接入。" if paths else "未检测到程序，请手动选择。")
                elif program == self.program.currentText().strip() and home == self.home.text().strip():
                    titles = result["titles"]
                    self.titles.addItems(titles)
                    source = {"afterimage": "随附 Skill 可用", "companion": "使用陪伴目录的 Skill",
                              "fallback": "未找到 Skill，可用基础查询"}.get(result.get("skill_source"))
                    self.status.setText(f"资料库可用 · {len(titles)} 部作品" + (f" · {source}" if source else ""))
                    if mode == "save":
                        self.changes = dict(enabled=True, afterimage=True, afterimage_program=program, afterimage_home=home)
                        self.accept()
            except (ValueError, KeyError, TypeError):
                self.status.setText("请检查陪伴扩展是否已更新，以及所选程序是否可用。")

        child.finished.connect(finish)
        child.errorOccurred.connect(lambda err: finish() if err == QProcess.ProcessError.FailedToStart else None)
        child.start(interpreter(), ["-B", "-m", "voice.settings_cli", "extension", "companion", "afterimage",
                                    "--data", "-"])
        child.write(json.dumps(request, ensure_ascii=False).encode("utf8"))
        child.closeWriteChannel()

    def done(self, result):
        if self.child:
            child, self.child = self.child, None
            child.kill()
            child.waitForFinished(1000)
        super().done(result)
