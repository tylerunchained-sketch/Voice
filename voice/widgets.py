"""Native Voice panel theme and reusable controls."""
import time

from PySide6.QtCore import QRectF, QSize, Signal, QVariantAnimation, QPointF, QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QColor, QIcon, QPainter, QPalette, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication, QAbstractButton, QButtonGroup, QComboBox, QFrame, QHBoxLayout, QLabel, QPushButton,
    QVBoxLayout, QSizePolicy, QSlider, QWidget,
)

COLORS = {
    "bg": "#101217", "surface": "#181b22", "raised": "#20242d", "field": "#13151b",
    "line": "#262b35", "line_strong": "#353b48", "text": "#e9ebf1", "muted": "#9aa2b4",
    "faint": "#687083", "accent": "#8ea6ff", "accent_hover": "#a5b8ff", "accent_soft": "#252f4d",
    "accent_ink": "#0d1020", "ok": "#7dd3a3", "ok_soft": "#1a3127", "warn": "#e8bf78",
    "warn_soft": "#352b1a", "bad": "#ef8a9a", "bad_soft": "#33202a",
}
STYLE = """
QWidget { color: %(text)s; }
QMainWindow, QWidget#central, QDialog { background: %(bg)s; }
QStackedWidget, QScrollArea, QWidget#page, QWidget#qt_scrollarea_viewport { background: transparent; border: none; }
QFrame#card { background: %(surface)s; border: 1px solid %(line)s; border-radius: 14px; }
QLabel#title { font-size: 17px; font-weight: 600; }
QLabel#cardTitle { font-size: 14px; font-weight: 600; }
QLabel#rowTitle { font-weight: 500; }
QLabel#headline { font-size: 15px; font-weight: 500; }
QLabel#caption { color: %(muted)s; }
QLabel#field { color: %(faint)s; font-size: 12px; font-weight: 600; }
QLabel#snippetTitle { font-weight: 600; }
QLabel#pill { background: %(raised)s; color: %(muted)s; border-radius: 10px; padding: 3px 10px; font-size: 12px; }
QLabel#pill[tone="ok"] { background: %(ok_soft)s; color: %(ok)s; }
QLabel#pill[tone="live"] { background: %(accent_soft)s; color: %(accent)s; }
QLabel#pill[tone="warn"] { background: %(warn_soft)s; color: %(warn)s; }
QLabel#pill[tone="bad"] { background: %(bad_soft)s; color: %(bad)s; }
QLabel#toast {
    background: %(raised)s; border: 1px solid %(line_strong)s; border-radius: 10px; padding: 9px 12px;
}
QFrame#banner { background: %(warn_soft)s; border: 1px solid #5c4a27; border-radius: 12px; }
QFrame#banner QLabel { color: %(warn)s; }
QFrame#snippet { background: %(field)s; border: 1px solid %(line)s; border-radius: 10px; }
QFrame#snippet:hover { border-color: %(line_strong)s; }

QPushButton {
    background: %(raised)s; border: 1px solid %(line_strong)s; border-radius: 9px; padding: 7px 14px;
}
QPushButton:hover { background: #282d38; border-color: #464d5c; }
QPushButton:pressed { background: #1a1d25; }
QPushButton:focus { border-color: %(accent)s; }
QPushButton:disabled { color: %(faint)s; border-color: %(line)s; background: %(surface)s; }
QPushButton#primary { background: %(accent)s; color: %(accent_ink)s; border: 1px solid %(accent)s; font-weight: 600; }
QPushButton#primary:hover { background: %(accent_hover)s; border-color: %(accent_hover)s; }
QPushButton#primary:disabled { background: #343b52; border-color: #343b52; color: #7d859b; }
QPushButton#danger { background: %(bad_soft)s; border-color: #5a3140; color: #ffd9df; font-weight: 600; }
QPushButton#danger:hover { background: #43252f; border-color: #74404f; }
QPushButton#mute:checked { background: %(warn_soft)s; border-color: #6b5528; color: %(warn)s; font-weight: 600; }
QPushButton#ghost {
    background: transparent; border: 1px solid transparent; color: %(muted)s; padding: 5px 10px;
}
QPushButton#ghost:hover { background: %(raised)s; color: %(text)s; }
QPushButton#ghost:checked { background: %(accent_soft)s; color: %(accent)s; }
QPushButton#ghost:disabled { color: #4a5160; background: transparent; }

QFrame#segmented, QFrame#nav { background: %(field)s; border: 1px solid %(line)s; border-radius: 10px; }
QFrame#nav { border-radius: 12px; }
QFrame#segmented QPushButton, QFrame#nav QPushButton {
    background: transparent; border: none; border-radius: 7px; padding: 6px 6px; color: %(muted)s;
}
QFrame#nav QPushButton { border-radius: 9px; padding: 7px 6px; font-weight: 500; }
QFrame#segmented QPushButton:hover, QFrame#nav QPushButton:hover { background: %(raised)s; color: %(text)s; }
QFrame#segmented QPushButton:checked, QFrame#nav QPushButton:checked {
    background: %(accent_soft)s; color: #e3e9ff; font-weight: 600;
}
QFrame#segmented QPushButton:disabled { color: #4a5160; }
QFrame#segmented QPushButton:checked:disabled { background: %(raised)s; color: %(faint)s; }

QComboBox, QLineEdit, QPlainTextEdit {
    background: %(field)s; border: 1px solid %(line)s; border-radius: 9px; padding: 6px 9px;
    selection-background-color: #3b4f86; selection-color: #ffffff;
}
QComboBox:hover, QLineEdit:hover, QPlainTextEdit:hover { border-color: %(line_strong)s; }
QComboBox:focus, QLineEdit:focus, QPlainTextEdit:focus { border-color: %(accent)s; }
QComboBox:disabled { color: %(faint)s; }
QCheckBox { spacing: 8px; }
QCheckBox::indicator { width: 14px; height: 14px; border: 1px solid %(faint)s; border-radius: 4px; }
QCheckBox::indicator:checked { border-color: %(accent)s; background: %(accent)s; }
QCheckBox::indicator:hover { border-color: %(accent_hover)s; }
QComboBox::drop-down { border: none; width: 26px; }
QComboBox QAbstractItemView {
    background: %(raised)s; border: 1px solid %(line_strong)s; padding: 4px; outline: 0;
    selection-background-color: %(accent_soft)s; selection-color: #ffffff;
}
QScrollBar:vertical { background: transparent; width: 8px; margin: 2px 0; }
QScrollBar::handle:vertical { background: #2c323e; border-radius: 3px; min-height: 30px; }
QScrollBar::handle:vertical:hover { background: #3d4553; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
QSlider { background: transparent; }
QSlider::groove:horizontal { height: 4px; background: %(line_strong)s; border-radius: 2px; }
QSlider::sub-page:horizontal { background: %(accent)s; border-radius: 2px; }
QSlider::handle:horizontal { width: 16px; height: 16px; margin: -6px 0; background: #eef1f8; border-radius: 8px; }
QSlider::handle:horizontal:hover { background: #ffffff; }
QMenu { background: %(raised)s; border: 1px solid %(line_strong)s; padding: 4px; }
QMenu::item { padding: 7px 18px; border-radius: 6px; }
QMenu::item:selected { background: %(accent_soft)s; }
QMenu::item:disabled { color: %(faint)s; }
QMenu::separator { height: 1px; background: %(line)s; margin: 4px 8px; }
QToolTip { background: %(raised)s; color: %(text)s; border: 1px solid %(line_strong)s; padding: 5px 8px; }
""" % COLORS


def apply_app_theme(app):
    """Fusion keeps the stylesheet consistent; the palette covers dialogs and placeholders."""
    app.setStyle("Fusion")
    palette = QPalette()
    roles = QPalette.ColorRole
    for role, color in (
        (roles.Window, COLORS["bg"]), (roles.WindowText, COLORS["text"]), (roles.Base, COLORS["field"]),
        (roles.AlternateBase, COLORS["surface"]), (roles.Text, COLORS["text"]), (roles.Button, COLORS["raised"]),
        (roles.ButtonText, COLORS["text"]), (roles.Highlight, "#3b4f86"), (roles.HighlightedText, "#ffffff"),
        (roles.ToolTipBase, COLORS["raised"]), (roles.ToolTipText, COLORS["text"]),
        (roles.PlaceholderText, COLORS["faint"]), (roles.Link, COLORS["accent"]),
    ):
        palette.setColor(role, QColor(color))
    for role in (roles.WindowText, roles.Text, roles.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(COLORS["faint"]))
    app.setPalette(palette)


def _label(text="", name=""):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setObjectName(name)
    return label


def _caption(text=""):
    label = _label(text, "caption")
    label.setWordWrap(True)
    return label


def _button(text, action, name=""):
    button = QPushButton(text)
    button.setObjectName(name)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.clicked.connect(action)
    return button


def _row(parent, *widgets, expand=None):
    row = QHBoxLayout()
    row.setSpacing(8)
    for widget in widgets:
        row.addWidget(widget, int(widget is expand))
    parent.addLayout(row)
    return row


class _Combo(QComboBox):
    """Fusion drops the arrow once the combo is styled, so draw a quiet chevron."""

    def wheelEvent(self, event):
        # The popup's list handles its own wheel events. Even a focused picker
        # must let the surrounding page scroll without activating an item.
        event.ignore()

    def paintEvent(self, event):
        super().paintEvent(event)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            color = QColor(COLORS["muted"] if self.isEnabled() else COLORS["faint"])
            painter.setPen(QPen(color, 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                                Qt.PenJoinStyle.RoundJoin))
            x, y = self.width() - 17, self.height() / 2
            painter.drawPolyline([QPointF(x - 4, y - 2), QPointF(x, y + 2), QPointF(x + 4, y - 2)])


def _combo(callback):
    combo = _Combo()
    combo.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    combo.setCursor(Qt.CursorShape.PointingHandCursor)
    combo.activated.connect(lambda index: callback(combo.itemData(index)))
    return combo


def _fill_combo(combo, options, selected):
    if combo.view().isVisible():
        return False
    with QSignalBlocker(combo):
        current = [(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())]
        if current != options:
            combo.clear()
            for label, data in options:
                combo.addItem(label, data)
        combo.setCurrentIndex(combo.findData(selected))
        combo.setToolTip(combo.currentText())
    return True


class _Segmented:
    """Exclusive pill choices; `update` mirrors server state without emitting clicks."""

    def __init__(self, choices, callback, *, name="segmented"):
        self.widget = QFrame(objectName=name)
        layout = QHBoxLayout(self.widget)
        layout.setContentsMargins(3, 3, 3, 3)
        layout.setSpacing(2)
        self.group = QButtonGroup(self.widget)
        self.buttons = {}
        for key, title in choices:
            button = _button(title, lambda checked, key=key: callback(key) if checked else None)
            button.setCheckable(True)
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            self.group.addButton(button)
            self.buttons[key] = button
            layout.addWidget(button)

    def update(self, selected, enabled=True):
        self.group.setExclusive(False)
        for key, button in self.buttons.items():
            button.setChecked(key == selected)
            button.setEnabled(enabled)
        self.group.setExclusive(True)


def _shorten(text, limit):
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


class _Switch(QAbstractButton):
    """A compact on/off switch; connect to `clicked` so server echoes never re-trigger actions."""

    def __init__(self, name):
        super().__init__()
        self.setCheckable(True)
        self.setAccessibleName(name)
        self.setToolTip(name)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setFixedSize(40, 22)
        self._offset = 0.0
        self._animation = QVariantAnimation(self, duration=140)
        self._animation.valueChanged.connect(self._move)
        self.toggled.connect(self._animate)

    def sizeHint(self):
        return QSize(40, 22)

    def _animate(self, checked):
        self._animation.stop()
        self._animation.setStartValue(self._offset)
        self._animation.setEndValue(1.0 if checked else 0.0)
        self._animation.start()

    def _move(self, value):
        self._offset = float(value)
        self.update()

    def paintEvent(self, _event):
        off, on = QColor(COLORS["line_strong"]), QColor(COLORS["accent"])
        t = self._offset
        track = QColor(
            round(off.red() + (on.red() - off.red()) * t), round(off.green() + (on.green() - off.green()) * t),
            round(off.blue() + (on.blue() - off.blue()) * t),
        )
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if not self.isEnabled():
                painter.setOpacity(0.4)
            rect = QRectF(1, 1, self.width() - 2, self.height() - 2)
            painter.setPen(QPen(QColor(COLORS["accent_hover"]), 1.5) if self.hasFocus() else Qt.PenStyle.NoPen)
            painter.setBrush(track)
            painter.drawRoundedRect(rect, rect.height() / 2, rect.height() / 2)
            knob = rect.height() - 6
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#ffffff" if t > 0.5 else "#d5d9e3"))
            painter.drawEllipse(QRectF(rect.left() + 3 + t * (rect.width() - 6 - knob), rect.top() + 3, knob, knob))


class _ElidedLabel(QLabel):
    def __init__(self, text, name=""):
        super().__init__()
        self.setObjectName(name)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._full = " ".join(text.split())
        self.setText(self._full)

    def resizeEvent(self, event):
        self.setText(self.fontMetrics().elidedText(self._full, Qt.TextElideMode.ElideRight, max(0, self.width())))
        super().resizeEvent(event)


class _SnippetRow(QFrame):
    activated = Signal()

    def __init__(self, label, text, *buttons):
        super().__init__(objectName="snippet")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(_shorten(text, 400))
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 8, 6, 8)
        layout.setSpacing(4)
        column = QVBoxLayout()
        column.setSpacing(1)
        column.addWidget(_ElidedLabel(label, "snippetTitle"))
        column.addWidget(_ElidedLabel(text, "caption"))
        layout.addLayout(column, 1)
        for button in buttons:
            layout.addWidget(button)

    def mousePressEvent(self, event):
        event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.activated.emit()
        super().mouseReleaseEvent(event)


class _Slider(QWidget):
    def __init__(self, label, limits, default, format_value, callback):
        super().__init__()
        self.format_value = format_value
        self.callback = callback
        self.label = _label(label)
        self.label.setMinimumWidth(34)
        self.value = _label("", "caption")
        self.value.setFixedWidth(50)
        self.value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setAccessibleName(label)
        self.slider.setCursor(Qt.CursorShape.PointingHandCursor)
        self.slider.setRange(*limits)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(lambda: callback(self.slider.value()))
        self.slider.setValue(default)
        self.slider.valueChanged.connect(self._render_value)
        self.slider.valueChanged.connect(lambda: self.timer.start(180))
        self.slider.sliderReleased.connect(lambda: self.timer.start(0))
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 2, 0, 2)
        layout.setSpacing(12)
        layout.addWidget(self.label)
        layout.addWidget(self.slider, 1)
        layout.addWidget(self.value)
        self._render_value(default)

    def _render_value(self, value):
        self.value.setText(self.format_value(value))


def make_icon():
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.GlobalColor.transparent)
    with QPainter(pixmap) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(COLORS["accent_soft"]))
        painter.drawRoundedRect(4, 4, 56, 56, 16, 16)
        painter.setPen(QPen(QColor(COLORS["accent"]), 5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        for x, height in ((20, 12), (32, 28), (44, 18)):
            painter.drawLine(x, 32 - height // 2, x, 32 + height // 2)
    return QIcon(pixmap)


class RecordingIndicator(QLabel):
    """A passive overlay, including while the main panel is in the tray."""
    LIMIT = 300

    def __init__(self):
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus
                         | Qt.WindowType.WindowTransparentForInput)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setStyleSheet("QLabel { color: #f4f6ff; padding: 8px 15px; font-size: 13px; }")
        self.timer = QTimer(self, interval=100)
        self.timer.timeout.connect(self.refresh)
        self.started = None
        self.hold = False

    def begin(self, started=None, *, hold=False):
        self.hold = hold
        self.started = time.perf_counter() if started is None else started
        self.timer.start()
        self.refresh()

    def end(self):
        self.started = None
        self.timer.stop()
        self.hide()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QColor("#41495c"))
        painter.setBrush(QColor("#191d26"))
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 16, 16)
        painter.end()
        super().paintEvent(event)

    def refresh(self):
        if self.started is None:
            return
        elapsed = time.perf_counter() - self.started
        if not 0 <= elapsed < self.LIMIT:
            self.end()
            return
        minutes, seconds = divmod(int(elapsed), 60)
        hint = "松开右 Alt 停止" if self.hold else "右 Alt 停止"
        label = (f'<span style="color:#ff7487">●</span> &nbsp;录音中 &nbsp;'
                 f'<b>{minutes:02}:{seconds:02}</b> / 05:00 &nbsp; · &nbsp; {hint}')
        if self.isVisible() and self.text() == label:
            return
        self.setText(label)
        self.adjustSize()
        screen = QApplication.primaryScreen()
        if screen is None:
            self.hide()
            return
        area = screen.availableGeometry()
        self.move(area.center().x() - self.width() // 2, area.top() + 16)
        self.show()


class ProcessingIndicator(QLabel):
    """Passive top overlay while released dictation audio finishes decoding."""

    def __init__(self):
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus
                         | Qt.WindowType.WindowTransparentForInput)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setStyleSheet("QLabel { color: #f4f6ff; padding: 8px 15px; font-size: 13px; }")

    def show_pending(self, count: int = 1):
        suffix = f"（{count}）" if count > 1 else ""
        label = (f'<span style="color:#6ea8fe">◌</span> &nbsp;识别中{suffix}… &nbsp;· &nbsp; '
                 f'保持当前输入框焦点')
        if not self.isVisible() or self.text() != label:
            self.setText(label)
            self.adjustSize()
            screen = QApplication.primaryScreen()
            if screen is None:
                self.hide()
                return
            area = screen.availableGeometry()
            self.move(area.center().x() - self.width() // 2, area.top() + 16)
            self.show()

    def end(self):
        self.hide()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QColor("#41495c"))
        painter.setBrush(QColor("#191d26"))
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 16, 16)
        painter.end()
        super().paintEvent(event)
