"""User-initiated local dictation setup. Never download on startup or replace a selection on failure."""
import os
from pathlib import Path
import threading

from PySide6.QtCore import QThread, Signal, Qt
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QLineEdit, QProgressBar, QVBoxLayout

from . import model_source
from .widgets import _button, _caption, _label, _row


class _Install(QThread):
    progress = Signal(str, int, int)

    def __init__(self, parent, directory, archive):
        super().__init__(parent)
        self.directory = directory
        self.archive = archive
        self.cancel = threading.Event()
        self.result = None
        self.reason = ""

    def run(self):
        last = None

        def report(stage, have, total):
            nonlocal last
            # Coalesce tiny network chunks. A stage change always reaches the UI.
            tick = stage, (have * 1000 // total if total else 0)
            if last != tick and not self.cancel.is_set():
                last = tick
                self.progress.emit(stage, have // 1024, total // 1024)

        try:
            self.result = model_source.install(self.directory, archive=self.archive,
                                               progress=report, cancelled=self.cancel.is_set)
        except model_source.Cancelled:
            self.reason = "已取消，原设置保持不变。"
        except Exception as error:
            self.reason = str(error) or "未能准备模型，请检查文件或网络后重试。"


class ModelDialog(QDialog):
    """Import a known public model or use any compatible extracted Qwen3-ASR model."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("设置本地听写")
        self.setMinimumWidth(415)
        self.resize(466, 385)
        self.result_path = None
        self.worker = None
        self._exiting = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)
        layout.addWidget(_label("Qwen3-ASR · 本地听写", "title"))
        layout.addWidget(_caption("识别在本机进行。已有 Sherpa ONNX 模型可直接选目录，其他引擎请在「设置」中选择。"))
        self.existing = _button("选择已解压的模型目录…", self._choose_model)
        layout.addWidget(self.existing)
        layout.addSpacing(5)
        size = round(model_source.SIZE / 1024**2)
        layout.addWidget(_label("准备 0.6B · INT8 模型", "rowTitle"))
        layout.addWidget(_caption(
            f"可从 sherpa-onnx 的 GitHub 发布页下载约 {size} MiB，或导入同一版本的 .tar.bz2。"
            "下载和解压会暂时占用约 2 GB。加载成功后启用本地识别，保留你选择的快捷键设置。"))
        self.location = QLineEdit(str(Path(os.environ.get("LOCALAPPDATA") or Path.home()) /
                                      "VoiceFramework" / "Models"))
        self.location.setAccessibleName("保存到")
        self.browse = _button("浏览…", self._choose_path)
        _row(layout, self.location, self.browse, expand=self.location)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(8)
        self.bar.hide()
        layout.addWidget(self.bar)
        self.note = _caption("仅点击「下载并启用」时联网。下载和导入都会核对文件校验值。")
        self.note.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.note)
        layout.addStretch()
        self.cancel = _button("取消", self.reject, "ghost")
        self.local = _button("导入压缩包…", self._choose_archive)
        self.download = _button("下载并启用", lambda: self._start(None), "primary")
        _row(layout, self.cancel, self.local, self.download, expand=self.download)
        self.cancel.setDefault(True)
        self.download.setAutoDefault(False)
        self._quit_connection = QApplication.instance().aboutToQuit.connect(self.abort)
        self.finished.connect(self.abort)

    def _choose_model(self):
        path = QFileDialog.getExistingDirectory(self, "选择包含 tokenizer 的 Qwen3-ASR 目录", self.location.text())
        if path:
            self.result_path = Path(path)
            self.accept()

    def _choose_path(self):
        path = QFileDialog.getExistingDirectory(self, "选择模型保存位置", self.location.text())
        if path:
            self.location.setText(path)

    def _choose_archive(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择 " + model_source.MODEL_DIR + ".tar.bz2",
                                              "", "Qwen3-ASR (*.tar.bz2)")
        if path:
            self._start(Path(path))

    def _start(self, archive):
        if self.worker:
            return
        folder = self.location.text().strip()
        if not folder or not Path(folder).is_absolute():
            self.note.setText("请选择模型保存目录。")
            return
        self.worker = _Install(self, Path(folder), archive)
        self.worker.progress.connect(self._progress)
        self.worker.finished.connect(self._finished)
        self._busy(True)
        self.bar.setRange(0, 0)
        self.note.setText("正在准备模型…")
        self.worker.start()

    def _busy(self, busy):
        for widget in (self.existing, self.location, self.browse, self.local, self.download):
            widget.setEnabled(not busy)
        self.bar.setVisible(busy)
        self.cancel.setEnabled(True)
        self.cancel.setText("取消任务" if busy else "取消")

    def _progress(self, stage, have, total):
        if not self.worker or self.worker.cancel.is_set():
            return
        self.bar.setRange(0, total)
        self.bar.setValue(have)
        self.note.setText(f"{stage}  {have / 1024:.1f} / {total / 1024:.1f} MiB" if total else stage)

    def _finished(self):
        worker, self.worker = self.worker, None
        if not worker:
            return
        worker.deleteLater()
        self._busy(False)
        if worker.cancel.is_set() or self._exiting:
            super().reject()
        elif worker.result is not None:
            self.result_path = worker.result
            self.accept()
        else:
            self.note.setText(worker.reason)

    def reject(self):
        if self.worker:
            self.worker.cancel.set()
            self.cancel.setEnabled(False)
            self.note.setText("正在取消并清理临时文件…")
            return
        super().reject()

    def abort(self):
        if self._exiting:
            return
        self._exiting = True
        self.disconnect(self._quit_connection)
        if self.worker:
            self.worker.cancel.set()
            self.worker.wait()
