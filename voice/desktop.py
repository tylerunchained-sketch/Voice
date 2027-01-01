"""Desktop panel. Only user actions can start a speech worker."""
from collections import deque
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
import time
from urllib.parse import unquote
import uuid

from PySide6.QtCore import QProcess, QSettings, Qt, QTimer, Slot
from PySide6.QtGui import QFont, QShortcut
from PySide6.QtWidgets import (
    QApplication, QFileDialog, QFrame, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMainWindow, QMessageBox,
    QDialog, QMenu, QPlainTextEdit, QScrollArea, QStackedWidget, QSystemTrayIcon, QVBoxLayout, QWidget,
)

from . import configuration, plugins
from .background import Background
from .config_store import reopen, write_fields
from .dictation_ui import DictationUI
from .preferences import OptionsDialog, cli_presets, option_key, read_json, save_cli, specification
from .service import Service, interpreter, isolate_access
from .session_ui import ConversationSettings
from .tts_skill import saved_skill
from .tts_skill_ui import SkillDialog
from .widgets import (
    STYLE, _ElidedLabel, _SnippetRow, _Switch, _shorten, _Segmented, _Slider, _button, _caption, _combo, _fill_combo, _label,
    _row, apply_app_theme, make_icon,
)


class VoicePanel(QMainWindow):
    def __init__(self, settings: QSettings):
        super().__init__()
        self.settings = settings
        self.control_id = uuid.uuid4().hex
        self._edited_during_session = set()
        self._editing_groups = set()
        self.service = Service(self)
        self.service.result.connect(self._event)
        self.service.channel.connect(self._channel_event)
        self.service.prepared.connect(self._prepared)
        self.service.model_status.connect(self._model_status)
        self.service.invalidated.connect(self._lost_preloads)
        self._load_labels = {}
        self._model_states = {}
        self._asr_idle = None
        self._loading_kind = None
        self._asr_unloaded = self._asr_unconfirmed = False
        self._tts_unloaded = False
        self._tts_unconfirmed = False
        self._manual_model = self._unload_after_stop = None
        self._asr_selection_before = None
        self._deferred_config = set()
        self._channel_state = ""
        self._can_post = False
        self._bridge_discord = None
        self._bridge_plugin = None
        self._posting = self._typed = None
        self._outbox = deque()
        self._advance = False
        self.background = None
        self._closed = False
        self._addon_windows = {}
        self._capture_ending = False
        self._recent = []
        self._preview = self._pending_model = self._setup_options = None
        self._choosing_model = False
        self._speech = ""
        self._state = ""
        self._picker_widgets = {}
        self.projects = read_json(settings, "t3/projects", {})
        self.worker = None
        self.action = None
        profile = configuration.profile_name()
        self.setWindowTitle("Voice" + (" · " + profile if profile else ""))
        font = QFont()
        font.setFamilies(["Segoe UI", "Microsoft YaHei UI"])
        font.setPointSize(10)
        self.setFont(font)
        self.setStyleSheet(STYLE)
        self.setMinimumSize(400, 520)
        self.resize(460, 720)
        self.setWindowIcon(make_icon())
        central = QWidget(objectName="central")
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(10)
        self._header(layout)
        self.nav = _Segmented((("home", "控制"), ("reader", "朗读"), ("chat", "对话"), ("settings", "设置")),
                              self.show_page, name="nav")
        layout.addWidget(self.nav.widget)
        self.pages = QStackedWidget()
        layout.addWidget(self.pages, 1)
        self._page_keys = []
        self._home(self._page("home"))
        self._reader(self._page("reader"))
        self._chat(self._page("chat"))
        self._settings(self._page("settings"))
        self.dictation = DictationUI(self, self.service)
        self.dictation.update.connect(self._dictation_update)
        self.dictation.notice.connect(self._notify)
        self.dictation.changed.connect(self._refresh)
        self.dictation.changed.connect(self._load_pending_model)
        self.dictation.changed.connect(self._resume_config)
        self._refresh_choices()
        self.notice = _label("", "toast")
        self.notice.setWordWrap(True)
        self.notice.hide()
        layout.addWidget(self.notice)
        self.notice_timer = QTimer(self, singleShot=True)
        self.notice_timer.timeout.connect(self.notice.hide)
        self.show_page("home")
        if self.settings.value("topmost", False, type=bool):
            self.topmost.setChecked(True)
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self._refresh()
        QShortcut("Esc", self, activated=self.stop)

    # ----- layout -----

    def _header(self, layout):
        icon = QLabel()
        icon.setPixmap(make_icon().pixmap(26, 26))
        title = _label("Voice", "title")
        self.pill = _label("就绪", "pill")
        self.topmost = _button("置顶", self._toggle_topmost, "ghost")
        self.topmost.setCheckable(True)
        self.topmost.setToolTip("让面板保持在其他窗口之上")
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(icon)
        row.addWidget(title)
        row.addSpacing(2)
        row.addWidget(self.pill)
        row.addStretch()
        row.addWidget(self.topmost)
        layout.addLayout(row)

    def _page(self, key):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body = QWidget(objectName="page")
        page = QVBoxLayout(body)
        page.setContentsMargins(0, 2, 4, 2)
        page.setSpacing(10)
        scroll.setWidget(body)
        self.pages.addWidget(scroll)
        self._page_keys.append(key)
        return page

    def show_page(self, key):
        if key == "reader" and not self.tts.currentData():
            key = "home"
        self.pages.setCurrentIndex(self._page_keys.index(key))
        self.nav.update(key)

    def _card(self, page, title=None, caption=None, trailing=None, *, stretch=0):
        frame = QFrame(objectName="card")
        page.addWidget(frame, stretch)
        contents = QVBoxLayout(frame)
        contents.setContentsMargins(16, 14, 16, 16)
        contents.setSpacing(8)
        if title:
            head = QHBoxLayout()
            head.setSpacing(12)
            column = QVBoxLayout()
            column.setSpacing(3)
            column.addWidget(_label(title, "cardTitle"))
            if caption:
                column.addWidget(_caption(caption))
            head.addLayout(column, 1)
            if trailing is not None:
                head.addWidget(trailing, 0, Qt.AlignmentFlag.AlignTop)
            contents.addLayout(head)
            contents.addSpacing(2)
        return contents

    def _store(self, changes, failure="无法保存设置，请检查配置目录后重试。"):
        if not changes:
            return True
        if self.settings.status() != QSettings.Status.NoError:
            self.settings = reopen(self.settings)
        try:
            write_fields(self.settings, changes)
        except OSError:
            self.settings = reopen(self.settings)
            if failure:
                self._notify(failure)
            return False
        return True

    def _toggle_topmost(self, checked):
        self._store({"topmost": checked}, "本次置顶设置只在当前窗口生效，未能保存。")
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, checked)
        self.show()

    @staticmethod
    def _field(card, text):
        card.addSpacing(2)
        card.addWidget(_label(text, "field"))

    @staticmethod
    def _switch_row(card, title, caption, switch):
        row = QHBoxLayout()
        row.setSpacing(12)
        column = QVBoxLayout()
        column.setSpacing(2)
        column.addWidget(_label(title, "rowTitle"))
        if caption:
            column.addWidget(_caption(caption))
        row.addLayout(column, 1)
        row.addWidget(switch, 0, Qt.AlignmentFlag.AlignVCenter)
        card.addLayout(row)

    def _home(self, page):
        card = self._card(page)
        self.playback_card = card.parentWidget()
        self.status = _label("准备就绪", "headline")
        self.status.setWordWrap(True)
        self.status.setMinimumHeight(36)
        card.addWidget(self.status)
        self.stop_button = _button("停止播报  (Alt + 反引号)", self.stop, "danger")
        self.mute = _button("静音", self._mute, "mute")
        self.mute.setCheckable(True)
        self.mute.setChecked(self.settings.value("muted", False, type=bool))
        self.mute.setMinimumWidth(90)
        _row(card, self.stop_button, self.mute, expand=self.stop_button)
        self.volume = _Slider("音量", (0, 150), self.settings.value("volume", 100, type=int),
                              lambda n: f"{n}%", lambda n: self._store({"volume": n}))
        self.rate = _Slider("语速", (80, 160), self.settings.value("speed", 100, type=int),
                            lambda n: f"{n / 100:.2f}x", lambda n: self._store({"speed": n}))
        for field in (self.volume, self.rate):
            card.addWidget(field)
            field.slider.valueChanged.connect(self._levels)

        card = self._card(page, "听写与转录", stretch=1)
        self.hint = _caption()
        card.addWidget(self.hint)
        self.quick_asr = _button("设置本地听写…", self._quick_asr, "primary")
        self.quick_agent = _button("复制给 Agent", self._copy_guide)
        self.quick_agent.setToolTip("把接入说明粘贴给 Agent，再写上想用的识别模型。")
        _row(card, self.quick_asr, self.quick_agent, expand=self.quick_asr)
        self._field(card, "最近转录")
        self.transcript = QPlainTextEdit(readOnly=True, placeholderText="转录结果会显示在这里")
        self.transcript.setMinimumHeight(72)
        card.addWidget(self.transcript, 1)
        self.retry = _button("重试发送", lambda: self.dictation.retry())
        self.retry.setToolTip("将这段转录重试发送到录音时的原 T3 对话")
        self.retry.hide()
        self.history = _button("历史", self._history, "ghost")
        self.copy = _button("复制", lambda: QApplication.clipboard().setText(self.transcript.toPlainText()))
        self.transcript_note = _caption()
        _row(card, self.transcript_note, self.retry, self.history, self.copy, expand=self.transcript_note)
        self.record = _button("开始录音", self._record, "primary")
        self.open_file = _button("选择 WAV 文件", self._choose_file)
        _row(card, self.record, self.open_file, expand=self.record)
        self.cancel_task = _button("取消任务  (Esc)", self.stop, "danger")
        card.addWidget(self.cancel_task)
        self.direct = self._switch("direct", "T3 直聊", False)
        self.direct.setToolTip("Side Chat 和新对话草稿只填入文字。")
        self._switch_row(card, "T3 直聊", "仅向 T3 主对话发送，其他输入框只填文字。", self.direct)

    def _reader(self, page):
        card = self._card(page, "朗读", stretch=1)
        self.engine_label = _caption()
        card.addWidget(self.engine_label)
        self.text = QPlainTextEdit(placeholderText="粘贴或输入要朗读的文字…")
        self.text.setMinimumHeight(174)
        self.text.textChanged.connect(self._refresh)
        card.addWidget(self.text, 1)
        self.read_count = _caption()
        self.save_snippet = _button("存为常用", self._add_snippet, "ghost")
        _row(card, self.read_count, _button("清空", self.text.clear, "ghost"), self.save_snippet,
             expand=self.read_count)
        self.read = _button("朗读  (Ctrl+Enter)", self.read_aloud, "primary")
        self.cancel = _button("停止", self.stop, "danger")
        _row(card, self.cancel, self.read, expand=self.read)
        for key in ("Ctrl+Return", "Ctrl+Enter"):
            QShortcut(key, self.text, activated=self.read_aloud, context=Qt.ShortcutContext.WidgetShortcut)
        card = self._card(page, "常用文本", "点一下载入编辑框，或直接朗读。")
        self.snippet_box = QVBoxLayout()
        card.addLayout(self.snippet_box)
        self.snippet_empty = _caption("还没有常用文本。写好一段后点「存为常用」。")
        card.addWidget(self.snippet_empty)
        self._snippets, self._snippet_pending, self._snippets_loaded = [], False, False
        saved = read_json(self.settings, "snippets", [])
        self._render_snippets([item for item in saved if isinstance(item, dict) and
                               all(isinstance(item.get(k), str) for k in ("label", "text"))])

    def _chat(self, page):
        card = self._card(page, "对话", trailing=_button("新开对话", self._new_chat, "ghost"), stretch=1)
        self.chat_hint = _caption()
        card.addWidget(self.chat_hint)
        self.messages = QPlainTextEdit(readOnly=True, placeholderText="在设置中选择 Agent 后即可对话。")
        self.messages.setMinimumHeight(150)
        card.addWidget(self.messages, 1)
        self.question = QPlainTextEdit(placeholderText="输入消息，Ctrl+Enter 发送")
        self.question.setMaximumHeight(90)
        card.addWidget(self.question)
        self.question.textChanged.connect(self._refresh)
        self.send = _button("发送", self._chat_send, "primary")
        self.interrupt = _button("打断", self._interrupt, "danger")
        self.live = _button("实时对话", self._live)
        self.commit_speech = _button("说完了", lambda: self.service.control("commit"), "ghost")
        _row(card, self.live, self.commit_speech, self.interrupt, self.send, expand=self.send)
        for key in ("Ctrl+Return", "Ctrl+Enter"):
            QShortcut(key, self.question, activated=self._chat_send, context=Qt.ShortcutContext.WidgetShortcut)
        card = self._card(page, "渠道")
        self.channel_hint = _caption()
        card.addWidget(self.channel_hint)
        self.channel_messages = QPlainTextEdit(readOnly=True)
        self.channel_messages.setMaximumHeight(100)
        card.addWidget(self.channel_messages)
        self.connect_channel = _button("连接", self._connect)
        self.post = _button("发送输入框文字到渠道", self._deliver)
        _row(card, self.connect_channel, self.post, expand=self.post)
        self._reply_id = None

    def _switch(self, key, title, default):
        switch = _Switch(title)
        switch.setChecked(self.settings.value(key, default, type=bool))
        switch._animation.stop()
        switch._move(float(switch.isChecked()))

        def change(checked):
            changes = {key: checked}
            if key == "direct" and checked:
                changes["hotkey"] = True
            if not self._store(changes):
                switch.setChecked(self.settings.value(key, default, type=bool))
                return
            if changes.get("hotkey"):
                self.hotkey.setChecked(True)
            self._configure()

        switch.clicked.connect(change)
        return switch

    def _settings(self, page):
        self.plugin_manager = Path(sys.executable).resolve().parent.parent / "Plugins.exe"
        self.has_manager = self.plugin_manager.is_file()
        self.add_features = _button("添加功能…", self._add_features)
        self.copy_guide = _button("复制给 Agent", self._copy_guide)
        self.copy_guide.setToolTip("复制本机路径和接入命令。也可以请 Agent 按官方接口制作新的语音合成插件。")
        _row(page, self.add_features, self.copy_guide)
        for kind, label in (("asr", "语音识别"), ("tts", "语音合成"), ("agent", "对话引擎"), ("channel", "渠道")):
            picker = self._picker(kind)
            setattr(self, kind, picker)
            config = _button("配置", lambda _=False, k=kind: self._options(k))
            if kind == "agent":
                self.agent_choices = ConversationSettings(picker, config, self._change_default,
                                                          self._adjust_channel, self._adjust_desktop, self._notify)
                self._agent_index = page.count()
                page.addWidget(self.agent_choices)
                self.agent_choices.live_changed.connect(self._position_conversation)
                self.desktop_controls = self.agent_choices.desktop
                self.channel_controls = self.agent_choices.channel
                card = self.agent_choices.options
            else:
                card = self._card(page, label)
                _row(card, picker, config, expand=picker)
            buttons = [config]
            if kind in ("tts", "asr"):
                load = _button("加载", lambda _=False, k=kind: self._model_button("load", k), "ghost")
                unload = _button("卸载", lambda _=False, k=kind: self._model_button("unload", k), "ghost")
                if kind == "tts":
                    unload.setToolTip("本次停止桌面和频道播报，保留识别与文字回复。点击加载可恢复。")
                    load.setToolTip("加载所选语音合成引擎，恢复桌面和频道播报。保留静音设置。")
                else:
                    unload.setToolTip("释放桌面和频道的识别模型，暂停频道收音。右 Alt 听写仍可按需加载。")
                    load.setToolTip("加载所选识别模型，恢复频道收音。切换时会先释放旧模型。")
                buttons.extend((load, unload))
                info = _caption("按需加载")
                self._load_labels[kind] = info
                _row(card, info, load, unload, expand=info)
                if kind == "tts":
                    self.tts_card = card.parentWidget()
                    self.tts_details = QWidget()
                    card.addWidget(self.tts_details)
                    card = QVBoxLayout(self.tts_details)
                    card.setContentsMargins(0, 0, 0, 0)
                    card.setSpacing(8)
                preload = self._switch("preload_" + kind, "启动时加载", False)
                setattr(self, "preload_" + kind, preload)
                self._switch_row(card, "启动时加载", "打开 Voice 时提前准备当前引擎。", preload)
            self._picker_widgets[kind] = buttons
            if kind == "channel":
                self._channel_access_controls(card)
            if kind == "asr":
                self.setup_asr = _button("准备 Qwen3-ASR 本地模型…", self._quick_asr)
                card.addWidget(self.setup_asr)
                self.hotkey = self._switch("hotkey", "右 Alt 听写", True)
                self._switch_row(card, "右 Alt 听写", "单击开始和停止，最长 5 分钟。", self.hotkey)
                self.hold = self._switch("hold", "按住说话", False)
                self._switch_row(card, "按住说话", "开启后松开右 Alt 即结束。", self.hold)
                card.addWidget(_button("听写文字和输入方式…", self._dictation_options))
                self.t3_launcher = _button("选择 T3 CLI…", self._launcher, "ghost")
                self.t3_launcher.setToolTip("用于右 Alt 直聊和手动选择项目时读取 T3 回复。")
                card.addWidget(self.t3_launcher)
            if kind == "tts":
                self.skill_button = _button("表达规则（TTS Skill）", self._edit_skill)
                self.skill_hint = _caption()
                card.addWidget(self.skill_button)
                card.addWidget(self.skill_hint)
                picker.currentIndexChanged.connect(self._skill_summary)
                self._skill_summary()
                self.global_stop = self._switch("global_stop", "全局停止", True)
                self._switch_row(card, "全局停止", "Alt + 反引号", self.global_stop)
            if kind == "agent":
                self.voice_control = self._switch("commands", "语音指令", True)
                self._switch_row(card, "语音指令", "切换模型、思考等级或新开对话。", self.voice_control)
                self.barge = self._switch("barge", "插话打断", True)
                self.barge_row = QWidget()
                barge_layout = QVBoxLayout(self.barge_row)
                barge_layout.setContentsMargins(0, 0, 0, 0)
                self._switch_row(barge_layout, "插话打断", "识别有效插话，短暂附和后继续播放。", self.barge)
                card.addWidget(self.barge_row)
                self.audio_options = _button("设备、断句和称呼…", self._advanced)
                card.addWidget(self.audio_options)

        card = self._card(page, "T3 回复自动朗读", "只读新回复。所选合成引擎会处理朗读正文。")
        self.narration_card = card.parentWidget()
        mode = configuration.schema("t3")["reply_mode"]
        self.reply_mode = _Segmented([(value, label) for label, value in mode["choices"]], self._set_reply_mode)
        card.addWidget(self.reply_mode.widget)
        self.reply_hint = _caption("跟随本机所有项目和新线程，包括后台项目。切回手动时保留原名单和开关。")
        card.addWidget(self.reply_hint)
        self.reply_error = _caption("暂时无法读取本机 T3 数据，正在重试。请检查 T3 是否已启动或版本是否兼容。")
        self.reply_error.hide()
        card.addWidget(self.reply_error)
        self.narration = self._switch("narrate", "过程播报", True)
        self._switch_row(card, "过程播报", "关闭后只读最终回复和等待你处理的提示。", self.narration)
        self.manual_projects = QWidget()
        manual = QVBoxLayout(self.manual_projects)
        manual.setContentsMargins(0, 0, 0, 0)
        self.hook_box = QVBoxLayout()
        manual.addLayout(self.hook_box)
        self.hook_empty = _caption("尚未选择项目。添加项目或选择自动跟随。")
        manual.addWidget(self.hook_empty)
        self._hook_projects = None
        self._refresh_hooks()
        manual.addWidget(_button("＋ 添加项目…", self._add_project, "ghost"))
        card.addWidget(self.manual_projects)
        self._show_reply_mode()
        self._extensions(page)
        page.addStretch()

    @staticmethod
    def _ctl_command():
        # Include the exact executable, never the user's settings, keys, or conversation.
        cli = Path(sys.executable).resolve().parent.parent / "VoiceCtl.exe"
        if cli.is_file():
            return "& '" + str(cli).replace("'", "''") + "'"
        root = str(Path(__file__).resolve().parents[1]).replace("'", "''")
        executable = interpreter().replace("'", "''")
        return (f"& {{ Push-Location -LiteralPath '{root}' -ErrorAction Stop\n"
                f"try {{ & '{executable}' -B -m voice.settings_cli @args }} finally {{ Pop-Location }} }}")

    def _copy_guide(self):
        command = self._ctl_command()
        prompt = ("请帮我配置这份 Voice。先在本机 PowerShell 运行下面的查询命令。\n"
                  f"{command} guide\n"
                  "用同一路径查询后台状态。获准重启后，先用返回的 instance 做 app restart --dry-run --instance 预检，忙时保留当前工作。\n"
                  f"{command} app status\n"
                  "根据接入指引，只配置我指定的模型或扩展。请先检查再安装，验证结果并告诉我如何撤销。\n"
                  "如需接入尚未适配的 TTS，运行 guide --tts 加引擎名，按 tts_plugin 和官方文档制作独立插件，"
                  "逐项验证支持的语气和副语言。\n"
                  "只听写时跳过以下步骤。若要语音回复，请在配置好目标 TTS 后按 guide 的 tts_skill.after_setup "
                  "查询目标引擎。让生成回复的外部 Agent 在播报前查询当前引擎，切换后重查：\n"
                  f"{command} tts-skill\n"
                  "Voice 内部会自动提供表达指引，读原文无需安装 Skill。")
        QApplication.clipboard().setText(prompt)
        self._notify("已复制接入说明。粘贴给 Agent，再写上想用的模型或扩展。")

    def _skill_summary(self):
        name = self.tts.currentData()
        self.skill_button.setVisible(bool(name))
        self.skill_hint.setVisible(bool(name))
        if name:
            try:
                source = "自定义" if saved_skill(self.settings, name) else "插件默认"
            except ValueError:
                source = "规则损坏，使用插件默认"
            self.skill_hint.setText(f"{self.tts.currentText()} · {source}。教 Agent 怎么用语气和声音标签。读原文无需另装。")

    def _edit_skill(self):
        name = self.tts.currentData()
        if not name:
            return
        with self._editing("engines"):
            dialog = SkillDialog(self, name, self._ctl_command())
            try:
                if not dialog.exec():
                    return
                body = dialog.pending.body if dialog.pending else None
            finally:
                dialog.deleteLater()
        self._skill_summary()
        self.service.bridge_control("tts_skill", engine=name, body=body)
        if self.action in ("live", "chat"):
            self.service.control("tts_skill", engine=name, body=body)
        self._notify("已保存。使用此引擎的 Voice 对话从下一轮回复生效，外部 Agent 请重新查询。")

    def _add_features(self):
        if self.tts.currentData():
            self._manage_plugins(self.plugin_manager)
            return
        menu = QMenu(self)
        menu.addSection("朗读与语音回复")
        for index in range(1, self.tts.count()):
            menu.addAction(self.tts.itemText(index), lambda checked=False, i=index: self._enable_tts(i))
        if self.has_manager:
            menu.addSeparator()
            menu.addAction("安装或管理插件…", lambda: self._manage_plugins(self.plugin_manager))
        menu.popup(self.add_features.mapToGlobal(self.add_features.rect().bottomLeft()))
        menu.aboutToHide.connect(menu.deleteLater)

    def _enable_tts(self, index):
        if self.tts.currentData() or not self.tts.isEnabled():
            return
        self.tts.setCurrentIndex(index)
        self.tts.activated.emit(index)
        if self.tts.currentData():
            page = self.pages.widget(self._page_keys.index("settings"))
            QTimer.singleShot(0, self, lambda: page.ensureWidgetVisible(self.tts_card))

    def _channel_access_controls(self, card):
        def section():
            widget = QWidget()
            layout = QVBoxLayout(widget)
            layout.setContentsMargins(0, 0, 0, 0)
            card.addWidget(widget)
            return widget, layout

        self._discord_access, discord = section()
        self.auto_connect_discord = self._switch("auto_connect_discord", "启动时自动连接 Discord", False)
        self._switch_row(discord, "启动时自动连接 Discord", "选用 Discord 时生效。手动断开后，本次运行不再自动连接。",
                         self.auto_connect_discord)
        self._plugin_access, plugin = section()
        self.auto_connect_plugin = _Switch("启动时自动连接此渠道")
        self.channel_extensions = _Switch("允许此渠道使用扩展")
        self._switch_row(plugin, "启动时自动连接此渠道", "仅在选用此插件时生效。", self.auto_connect_plugin)
        self._switch_row(plugin, "允许此渠道使用扩展", "支持时可使用已启用的陪伴等扩展，包括主动发送。更改渠道配置后需重新授权。",
                         self.channel_extensions)
        self.auto_connect_plugin.clicked.connect(lambda checked: self._set_channel_access("auto_connect", checked))
        self.channel_extensions.clicked.connect(lambda checked: self._set_channel_access("extensions", checked))
        self.channel.currentIndexChanged.connect(self._show_channel_access)
        self._show_channel_access()

    def _show_channel_access(self):
        name = self.channel.currentData()
        plugin = bool(name and name != "discord")
        self._discord_access.setVisible(not plugin)
        self._plugin_access.setVisible(plugin)
        if plugin:
            access = configuration.values(self.settings, "channel_access." + name)
            self.auto_connect_plugin.setChecked(access["auto_connect"])
            self.channel_extensions.setChecked(access["extensions"])

    def _set_channel_access(self, key, checked):
        name = self.channel.currentData()
        if not name or name == "discord":
            return
        try:
            changes = configuration.plan(self.settings, {"channel_access." + name: {key: checked}})
        except ValueError as error:
            self._notify(str(error))
            self._show_channel_access()
            return
        if self._store(changes):
            self.apply_config_change(changes)
        else:
            self._show_channel_access()

    def _extensions(self, page):
        names = plugins.names("extension")
        for name in names:
            title = "陪伴扩展" if name == "companion" else name
            card = self._card(page, title, "可在连接期间调整设置。资料和日记保存在本机。")
            _row(card, _button("配置", lambda _=False, n=name: self._extension_settings(n)),
                 _button("打开面板", lambda _=False, n=name: self._extension_panel(n)))
            if name == "companion":
                self.film_link = _button("", self._films, "ghost")
                card.addWidget(self.film_link)
                self._film_label()

    def _film_label(self):
        if hasattr(self, "film_link"):
            opts = read_json(self.settings, option_key("extension", "companion"), {})
            linked = opts.get("enabled") and opts.get("afterimage")
            self.film_link.setText("Afterimage 已接入 · 查看作品" if linked else "接入 Afterimage…")

    def _films(self):
        from .afterimage_ui import FilmLibrary

        with self._editing("extension.companion"):
            options = configuration.values(self.settings, "extension.companion")
            dialog = FilmLibrary(self, options)
            try:
                if dialog.exec():
                    edits = {key: value for key, value in dialog.changes.items() if value != options.get(key)}
                    self._save_extension_fields("companion", edits)
            finally:
                dialog.deleteLater()

    def _extension_settings(self, name):
        group = "extension." + name
        dialog = OptionsDialog(self, "extension", name, configuration.values(self.settings, group))
        try:
            if dialog.exec():
                edits = {key: value for key, value in dialog.options().items()
                         if value != dialog.initial_options.get(key)}
                self._save_extension_fields(name, edits, validated=True)
        finally:
            dialog.deleteLater()

    def _save_extension_fields(self, name, fields, *, validated=False, live=False):
        if not fields:
            return
        group = "extension." + name
        try:
            # OptionsDialog already validated the edited controls against its worker's schema.
            if not validated:
                specs = configuration.schema(group)
                fields = {key: configuration.validate(specs[key], value) for key, value in fields.items()}
            # A modal dialog runs a nested event loop. Channel updates may already be saved.
            current = configuration.values(self.settings, group)
            updated = {**current, **fields}
            if updated == current:
                return
            configuration.validate_group(group, updated)
        except (KeyError, ValueError) as error:
            prefix = "陪看间隔已在当前会话生效，未写入配置。" if live else "扩展设置未能保存。"
            self._notify(prefix + str(error))
            return
        failure = ("扩展设置无法写入，本次调整只在连接期间生效。" if live else
                   "扩展设置未能保存，当前连接仍使用原设置。请检查配置目录后重试。")
        if self._store({option_key("extension", name): json.dumps(updated, ensure_ascii=False)}, failure) and not live:
            self._refresh_extensions()

    def _refresh_extensions(self):
        from .addons import installed

        self._film_label()
        if self.service.bridge is None or (self._bridge_discord is None and self._bridge_plugin is None):
            self._notify("扩展设置已保存。")
            return
        current = self.spec("channel")
        if self._bridge_plugin is not None:
            allowed = (current == self._bridge_plugin and
                       configuration.values(self.settings, "channel_access." + current["name"])["extensions"])
            if not allowed:
                self._bridge_plugin = None
        else:
            allowed = current["name"] == "discord" and current["options"] == self._bridge_discord
        if not allowed:
            # Never authorize a new audience while a different channel is still connected.
            self.service.bridge_control("extensions", extensions={})
            self._notify("频道配置或授权已变化。已暂停原连接上的扩展，重新连接后将使用新设置。")
            return
        self.service.bridge_control("extensions", extensions=installed(self.settings))

    def _extension_panel(self, name):
        from .addons import identity

        if name in self._addon_windows:
            self._notify("面板已打开，请从任务栏切换。")
            return
        child = self._addon_windows[name] = QProcess(self)
        isolate_access(child)

        def finish(code):
            self._addon_windows.pop(name, None)
            if code and not self._closed:
                try:
                    reason = json.loads(bytes(child.readAllStandardOutput()))["error"]
                except (ValueError, KeyError):
                    reason = "请检查扩展及其依赖。"
                self._notify("无法打开扩展面板。" + reason)
            child.deleteLater()

        child.finished.connect(lambda code, _: finish(code))
        child.errorOccurred.connect(lambda error: finish(1) if error == QProcess.ProcessError.FailedToStart else None)
        child.start(interpreter(), ["-B", "-m", "voice.addons", name])
        payload = dict(options=configuration.values(self.settings, "extension." + name), identity=identity(self.settings))
        child.write(json.dumps(payload).encode("ascii") + b"\n")
        child.closeWriteChannel()

    def _adjust_channel(self, key, **change):
        if key == self.service.bridge:
            self.service.bridge_control("adjust", **change)
        else:
            self.channel_controls.clear()

    def _adjust_desktop(self, key, **change):
        if key == self.service.active and self.action == "live":
            self.service.control("adjust", **change)
        else:
            self.desktop_controls.clear()

    def _manage_plugins(self, manager):
        child = QProcess()
        isolate_access(child)
        child.setProgram(str(manager))
        child.setWorkingDirectory(str(manager.parent))
        result = child.startDetached()
        launched = result[0] if isinstance(result, tuple) else result
        if not launched:
            self._notify("未能打开插件管理器，请检查解压目录。")

    def _picker(self, kind):
        def select(name):
            previous = self.settings.value(kind, "", type=str)
            if name == previous:
                return
            if not self._store({kind: name}):
                combo.setCurrentIndex(max(0, combo.findData(previous)))
                self._refresh()
                return
            self._model_states.pop(kind, None)
            if kind == "agent":
                self._refresh_choices()
            self._configure()
            if kind == "asr":
                self._change_asr_selection(previous)
            elif kind == "tts" and not name:
                self._disable_tts()
            elif kind == "tts" and not previous:
                self._load_labels["tts"].setText(self._idle_label("tts"))
                self._load_labels["tts"].setToolTip("")
                if self.service.bridge is not None:
                    self._notify("已启用桌面朗读。要在当前频道播报，请点「加载」。")
            elif kind == "tts" and self.service.warming_tts:
                self._model_button("unload", "tts")
            elif self.service.process is not None and kind in ("tts", "agent", "channel"):
                self._request("unload", kind=kind)

        combo = _combo(select)
        names = plugins.names(kind)
        if kind == "tts":
            self._has_tts_plugin = any(name not in plugins.BUILTINS[kind] for name in names)
        options = [("不启用", "")] + [(plugins.label(kind, name), name) for name in names]
        saved = self.settings.value(kind, "", type=str)
        _fill_combo(combo, options, saved if saved in names else "")
        return combo

    def spec(self, kind):
        return specification(self.settings, kind, getattr(self, kind).currentData())

    def _sync_breeze(self):
        if self.tts.currentData() != "breeze":
            return
        options = self.spec("tts")["options"]
        if self.service.bridge is not None:
            self.service.bridge_control("breeze_reference", options=options)
        if self.action in ("live", "chat"):
            self.service.control("breeze_reference", options=options)

    def _options(self, kind):
        spec = self.spec(kind)
        if not spec["name"]:
            return
        if kind == "channel" and spec["name"] == "qq":
            from .qq_setup_ui import edit
            if edit(self, spec["options"]):
                self._show_channel_access()
                self._notify("QQ 设置已保存")
                if self.service.process and spec != self.spec(kind):
                    self._request("unload", kind=kind)
            return
        cli = kind == "agent" and spec["name"] == "cli"
        dialog = OptionsDialog(self, kind, spec["name"], spec["options"],
                               presets=cli_presets(self.settings) if cli else None,
                               legacy_window=cli and read_json(self.settings, option_key("extension", "companion"),
                                                               {}).get("daily_astra_544k") is True)
        if dialog.exec():
            options = dialog.options()
            key = option_key(kind, spec["name"])
            initial = getattr(dialog, "initial_options", None)
            if (isinstance(initial, dict) and "idle_minutes" in options
                    and {**initial, "idle_minutes": options["idle_minutes"]} == options):
                options = dict(spec["options"], idle_minutes=options["idle_minutes"])
            if dialog.preview:
                if self._tts_unloaded:
                    self._notify(f"语音合成{self._idle_label('tts')}，请先点击加载再试听。")
                elif self.mute.isChecked() or self.action:
                    self._notify("请先取消静音并结束当前任务，再试听。")
                else:
                    self._preview = key, options
                    self._request("read", text=dialog.sample.text().strip(),
                                  tts=dict(name=spec["name"], options=options))
            else:
                draft = configuration.Draft(self.settings)
                if cli:
                    save_cli(draft, options, dialog.presets)
                    if dialog.codex_window and dialog.codex_window.reset:
                        from .preferences import retire_legacy_window
                        retire_legacy_window(draft)
                else:
                    draft.save(key, options)
                if not self._store(draft.pending):
                    dialog.deleteLater()
                    return
                if kind == "agent":
                    self._refresh_choices()
                if kind == "channel":
                    self._show_channel_access()
                if key == option_key("tts", "breeze"):
                    self._sync_breeze()
                self._notify("设置已保存")
                if kind in ("asr", "tts") and "idle_minutes" in options:
                    self.service.set_idle_minutes(kind, spec["name"], options["idle_minutes"])
                    if {**spec["options"], "idle_minutes": options["idle_minutes"]} == options:
                        dialog.deleteLater()
                        return
                if kind == "asr" and spec["options"] != options:
                    self._change_asr_selection()
                    dialog.deleteLater()
                    return
                if self.service.process and spec["options"] != options:
                    if kind == "tts" and spec["name"] == "breeze":
                        from .breeze import same_server
                        if same_server(spec["options"], options):
                            dialog.deleteLater()
                            return
                    self._request("unload", kind=kind)
        dialog.deleteLater()

    def _quick_asr(self):
        from .model_ui import ModelDialog

        if self._choosing_model or self._closed:
            return
        dialog = ModelDialog(self)
        self._choosing_model = True
        self._refresh()
        try:
            if dialog.exec() and dialog.result_path and not self._closed:
                self._pending_model = dialog.result_path
        finally:
            self._choosing_model = False
            dialog.abort()
            dialog.deleteLater()
        self._load_pending_model()
        self._refresh()

    def _load_pending_model(self):
        if (self._closed or not self._pending_model or self.action or self.dictation.sessions
                or self._choosing_model):
            return
        previous = specification(self.settings, "asr", "qwen3_asr")["options"]
        options = dict(model=str(self._pending_model), backend="onnx", provider="cpu",
                       vocabulary=previous.get("vocabulary", ""), threads=previous.get("threads", 4))
        self._setup_options = options
        self._pending_model = None
        self._request("load", kind="asr", asr={"name": "qwen3_asr", "options": options})

    def _dictation_options(self):
        from .dictation_text import validate

        options = read_json(self.settings, "dictation", {})
        schema = configuration.dictation_fields()
        dialog = OptionsDialog(self, "asr", "听写文字和输入方式", options, schema=schema)
        dialog.section = "dictation"
        while dialog.exec():
            try:
                options = dialog.options()
                validate(options)
            except ValueError as error:
                dialog.hint.setText(str(error))
                continue
            if self._store({"dictation": json.dumps(options, ensure_ascii=False)}):
                self._notify("已保存，下一次右 Alt 听写生效")
            break
        dialog.deleteLater()

    def _advanced(self):
        fields = configuration.audio_fields()
        saved = read_json(self.settings, "audio", {})
        if not self.tts.currentData():
            fields = [field for field in fields if field["key"] != "output"]
        dialog = OptionsDialog(self, "agent", "设备与实时语音", saved, schema=fields)
        dialog.section = "audio"
        dialog.discover_devices()
        if dialog.exec():
            self._store({"audio": json.dumps({**saved, **dialog.options()}, ensure_ascii=False)})
        dialog.deleteLater()

    def input_device(self):
        return read_json(self.settings, "audio", {}).get("input") or None

    def _configure(self):
        if self.background:
            self.background.configure()
        self._refresh()

    def _position_conversation(self, connected):
        # Show live controls first. Keep a visible editor in view as the card moves.
        scroll = self.pages.widget(self._page_keys.index("settings"))
        page = scroll.widget().layout()
        card = self.agent_choices
        follow = not card.visibleRegion().isEmpty() or (connected and not scroll.isVisible())
        page.insertWidget(0 if connected else self._agent_index, card)
        if follow:
            page.activate()
            scroll.verticalScrollBar().setValue(card.y() - page.contentsMargins().top())

    def _default_edited(self, kind, name):
        saved = self._edited_during_session
        return (kind in saved or option_key(kind, name) in saved
                or kind == "agent" and "cli/presets" in saved)

    def _refresh_choices(self):
        spec = self.spec("agent")
        self.agent_choices.render_defaults(spec, cli_presets(self.settings),
                                           separate=self._default_edited("agent", spec["name"]))

    def _change_default(self, field, value):
        spec = self.spec("agent")
        if spec["name"] not in ("cli", "chat_api") or self.action not in (None, "live") or self.dictation.sessions:
            self._refresh_choices()
            return
        if field == "model" and not value and spec["name"] == "chat_api":
            self._refresh_choices()
            self._notify("请填写模型 ID")
            return
        options = spec["options"]
        if value == options.get(field, ""):
            return
        if field == "provider":
            saved = cli_presets(self.settings).get(value, {})
            options = dict(saved, cwd=options.get("cwd", ""))
        options[field] = value
        draft = configuration.Draft(self.settings)
        if spec["name"] == "cli":
            save_cli(draft, options)
        else:
            draft.save(option_key("agent", spec["name"]), options)
        if self._store(draft.pending):
            if self.action == "live":
                self._edited_during_session.update(draft.pending)
            self._notify("已保存对话默认值")
        self._refresh_choices()

    def _change_asr_selection(self, previous=None):
        self._asr_idle = None
        state = self.channel_controls.state
        listening = self.service.bridge is not None and (not state or state.get("listening"))
        if not self.service.has_asr and not listening:
            self._load_labels["asr"].setText(self._idle_label("asr"))
            return
        # An idle channel still owns its model. Change both owners in a single
        # operation instead of leaving the previous selection pinned there.
        self._asr_selection_before = previous
        load = self.asr.currentData() and not self._asr_unloaded
        self._model_button("load" if load else "unload", "asr")

    def _disable_tts(self):
        # The picker may be hidden, but the worker and a channel can still own the engine.
        if self.service.bridge is not None or self.service.process is not None or self.service.has_tts:
            self._model_button("unload", "tts")

    def _model_button(self, action, kind):
        if action == "unload" and self.action == "load" and self._manual_model == kind:
            self._unload_after_stop = kind
            self._load_labels[kind].setText("卸载中…")
            self.service.stop(unloading_next=True)
            self._refresh()
            return
        self._request(action, kind=kind, channel_id=self.service.bridge, **{"manual_" + kind: True})

    def _idle_label(self, kind):
        if kind == "asr" and self._asr_unloaded:
            return "卸载未确认" if self._asr_unconfirmed else "已卸载"
        if kind == "tts" and self._tts_unloaded:
            return "卸载未确认" if self._tts_unconfirmed else "已卸载"
        return "按需加载"

    def _preload(self):
        for kind in ("asr", "tts"):
            if (kind == "tts" and self._tts_unloaded) or (kind == "asr" and self._asr_unloaded):
                self._load_labels[kind].setText(self._idle_label(kind))
                continue
            spec = self.spec(kind)
            if spec["name"] and getattr(self, "preload_" + kind).isChecked():
                self._model_states[kind] = "loading"
                self._load_labels[kind].setText("加载中…")
                self.service.preload(kind, spec)

    def _lost_preloads(self):
        self._asr_idle = None
        self._model_states.clear()
        for kind, label in self._load_labels.items():
            if self._manual_model == kind:
                continue
            label.setText(self._idle_label(kind))
            label.setToolTip("")
        if not self._manual_model:
            self._loading_kind = None

    def _prepared(self, event):
        if (self._closed or event["kind"] == self._loading_kind
                or (event["kind"] == "tts" and self._tts_unloaded)
                or (event["kind"] == "asr" and self._asr_unloaded)):
            return
        if event["event"] == "load_progress":
            self._load_progress(event)
            return
        label = self._load_labels[event["kind"]]
        self._model_states[event["kind"]] = {"done": "ready", "error": "failed"}.get(event["event"], "on_demand")
        if event["kind"] == "asr":
            self._asr_idle = None
        label.setToolTip("")
        label.setText({"done": "已就绪", "error": "加载失败"}.get(event["event"], "按需加载"))
        if event["event"] == "error":
            label.setToolTip(event["text"])
            self._notify(event["text"])

    def _load_progress(self, event):
        label = self._load_labels[event["kind"]]
        label.setText(f"{event['stage']} · {event['elapsed']} 秒")

    def _model_status(self, event):
        kind = event.get("kind")
        if (self._closed or kind not in ("asr", "tts") or self._loading_kind == kind
                or event.get("engine") != getattr(self, kind).currentData()
                or (kind == "tts" and self._tts_unloaded)
                or (kind == "asr" and self._asr_unconfirmed)):
            return
        state = event.get("state")
        labels = {"sleeping": "空闲已释放", "waking": "正在重新加载…", "ready": "已就绪",
                  "release_failed": "空闲释放未确认"}
        if state not in labels:
            return
        self._model_states[kind] = {"waking": "loading", "release_failed": "unconfirmed"}.get(state, state)
        if kind == "asr":
            self._asr_idle = event["engine"] if state != "ready" else None
            if self._asr_unloaded:
                labels["ready"] = "桌面已就绪"
        label = self._load_labels[kind]
        label.setText(labels[state])
        label.setToolTip("下次使用自动加载，也可以提前点击加载。" if state == "sleeping" else "")
        if state == "release_failed":
            self._notify("空闲释放未确认，请先点击卸载，再重新加载。")

    @contextmanager
    def _editing(self, group):
        self._editing_groups.add(group)
        try:
            yield
        finally:
            self._editing_groups.discard(group)

    def check_config_change(self, request):
        """An unfinished local edit must never silently replace an agent's accepted update."""
        patch = request.get("patch", {})
        undo = request["action"] == "undo"
        if self._editing_groups and (undo or self._editing_groups.intersection(patch)):
            raise ValueError("面板正在编辑此组设置，请完成编辑后重试。")
        sliders = {"speed": self.rate, "volume": self.volume}
        for key, field in sliders.items():
            if (field.slider.isSliderDown() or field.timer.isActive()) and (undo or key in patch.get("desktop", {})):
                raise ValueError("面板正在调整音量或语速，请稍后刷新设置。")
        for dialog in self.findChildren(OptionsDialog):
            if not dialog.isVisible():
                continue
            group = getattr(dialog, "section", f"{dialog.kind}.{dialog.name}")
            if (undo or group in patch or dialog.kind in patch.get("engines", {})
                    or group == "agent.cli" and any(g.startswith("cli.") for g in patch)):
                raise ValueError("该组设置正在面板中编辑，请在编辑结束后重试。")
        if (self._choosing_model or self._setup_options or self._pending_model) and (
                undo or "asr.qwen3_asr" in patch or "asr" in patch.get("engines", {})):
            raise ValueError("正在设置本地听写，请在模型加载完毕后重试。")
        if self._manual_model and (undo or self._manual_model in patch.get("engines", {})
                                   or f"{self._manual_model}.{getattr(self, self._manual_model).currentData()}" in patch):
            raise ValueError("正在切换语音模型，请在操作完成后重试。")
        if self._preview and (undo or "tts" in patch.get("engines", {})
                              or f"tts.{self.tts.currentData()}" in patch):
            raise ValueError("正在试听并保存音色，请在试听结束后重试。")

    def _resume_config(self):
        if self._deferred_config and not self._closed and not self.dictation.sessions and not self.action:
            pending, self._deferred_config = self._deferred_config, set()
            self.apply_config_change(pending)

    def apply_config_change(self, changes, *, before_models=None):
        changed = set(changes)
        if before_models is not None:
            for key in changes:
                if not key.startswith(("options/asr/", "options/tts/")):
                    continue
                before = before_models.get(key, {})
                after = read_json(self.settings, key, {})
                if before.get("idle_minutes") != after.get("idle_minutes"):
                    _, kind, name = key.split("/", 2)
                    self.service.set_idle_minutes(kind, unquote(name), after.get("idle_minutes"))
                    if {**before, "idle_minutes": 0} == {**after, "idle_minutes": 0}:
                        # Leave a pending load, a connected channel, and the
                        # currently reported model state untouched.
                        changed.discard(key)
            if not changed:
                return "ready"
        if self.action == "live":
            self._edited_during_session.update(changed)
        if self.dictation.sessions:
            # Keep the physical key handler and delivery target from the start of this utterance.
            self._deferred_config.update(changed & {"hotkey", "hold", "direct", "global_stop", "asr", "tts"})
            changed.difference_update(self._deferred_config)
        if self.action and "tts" in changed and not self.settings.value("tts", "", type=str):
            # Keep the stop/mute controls for a running task until it can release the old voice.
            self._deferred_config.add("tts")
            changed.remove("tts")
        had_tts = bool(self.tts.currentData())
        for key, (_, default) in configuration.SWITCHES.items():
            if key not in changed:
                continue
            value = self.settings.value(key, default, type=bool)
            if key == "topmost":
                visible = self.isVisible()
                self.topmost.setChecked(value)
                self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, value)
                if visible:
                    self.show()
            elif key == "muted":
                self.mute.setChecked(value)
                self._mute(value, persist=False)
            else:
                control = {"commands": self.voice_control, "narrate": self.narration}.get(key)
                (control if control is not None else getattr(self, key)).setChecked(value)
        for key, field in (("volume", self.volume), ("speed", self.rate)):
            if key in changed:
                field.timer.stop()
                field.slider.setValue(self.settings.value(key, 100, type=int))
                field.timer.stop()
        for kind in plugins.BUILTINS:
            if kind in changed:
                picker = getattr(self, kind)
                name = self.settings.value(kind, "", type=str)
                picker.setCurrentIndex(max(0, picker.findData(name)))
            if kind in self._load_labels and (kind in changed or option_key(kind, getattr(self, kind).currentData()) in changed):
                if kind == "asr":
                    self._asr_idle = None
                self.service.cancel_preload(kind)
                self._model_states.pop(kind, None)
                self._load_labels[kind].setText(self._idle_label(kind))
                self._load_labels[kind].setToolTip("")
                if kind == self._loading_kind:
                    self._loading_kind = None
        if option_key("tts", "breeze") in changed:
            self._sync_breeze()
        channel_changed = "channel" in changed or any(k.startswith("options/channel/") for k in changed)
        access_changed = option_key("channel_access", self.channel.currentData() or "") in changed
        if channel_changed or access_changed:
            self._show_channel_access()
        if self.service.bridge is not None and channel_changed:
            self._notify("已保存新的渠道设置。当前连接和发送对象保持不变，重新连接后切换。")
        if (any(key.startswith("options/extension/") for key in changed)
                or self._bridge_plugin is not None and (channel_changed or access_changed)
                and (self._bridge_plugin != self.spec("channel") or not self.channel_extensions.isChecked())):
            self._refresh_extensions()
        elif (access_changed and self.service.bridge is not None and self._bridge_plugin is None
              and self.channel_extensions.isChecked()):
            self._notify("已保存授权，重新连接后生效。")
        if "agent" in changed or "cli/presets" in changed or any(k.startswith("options/agent/") for k in changed):
            self._refresh_choices()
        if "t3/reply_mode" in changed:
            self._show_reply_mode()
        if "t3/projects" in changed:
            self.projects = read_json(self.settings, "t3/projects", {})
            self._refresh_hooks()
        if "snippets" in changed:
            self._render_snippets(read_json(self.settings, "snippets", []))
        self._configure()
        if "tts" in changed and had_tts and not self.tts.currentData():
            self._disable_tts()
        if self._deferred_config and self.dictation.sessions:
            return "after_dictation"
        return "next_use" if self.action or self.service.bridge is not None else "ready"

    def _launcher(self):
        with self._editing("t3"):
            path = QFileDialog.getOpenFileName(self, "选择 T3 Code CLI", "", "T3 CLI (*.cmd *.exe)")[0]
        if path and self._store({"t3/launcher": path}):
            self._configure()

    def _set_reply_mode(self, mode):
        self._store({"t3/reply_mode": mode})
        self._show_reply_mode()
        self._configure()

    def _show_reply_mode(self):
        mode = configuration.values(self.settings, "t3")["reply_mode"]
        self.reply_mode.update(mode)
        self.manual_projects.setVisible(mode == "manual")
        self.reply_hint.setVisible(mode == "auto")
        if mode != "auto":
            self.reply_error.hide()

    def _add_project(self):
        with self._editing("t3"):
            path = QFileDialog.getExistingDirectory(self, "添加 T3 项目")
        if path:
            self._toggle_project_hook(path, True)

    def _toggle_project_hook(self, path, enabled):
        projects = self.projects | {str(Path(path)): enabled}
        if self._store({"t3/projects": json.dumps(projects, ensure_ascii=False)}):
            self.projects = projects
        self._refresh_hooks()
        self._configure()

    def _refresh_hooks(self):
        self._render_hooks([dict(project=k, enabled=v) for k, v in self.projects.items()])

    def _save_snippets(self, snippets, note):
        if self._store({"snippets": json.dumps(snippets, ensure_ascii=False)}, "无法保存常用文本，请检查设置目录。"):
            self._render_snippets(snippets)
            self._notify(note)

    def _render_snippets(self, snippets, *, loaded=True):
        if snippets == self._snippets and (not loaded or self._snippets_loaded):
            return
        self._snippets = [dict(item) for item in snippets]
        if loaded:
            self._snippets_loaded = True
        while self.snippet_box.count():
            row = self.snippet_box.takeAt(0).widget()
            row.hide()
            row.deleteLater()
        for index, item in enumerate(self._snippets):
            read = _button("朗读", lambda checked=False, text=item["text"]: self._read(text), "ghost")
            delete = _button("✕", lambda checked=False, index=index: self._delete_snippet(index), "ghost")
            delete.setToolTip("删除")
            row = _SnippetRow(item["label"], item["text"], read, delete)
            row.activated.connect(lambda item=item: self._load_snippet(item))
            self.snippet_box.addWidget(row)
        self.snippet_empty.setVisible(not self._snippets)
        self.save_snippet.setEnabled(self._snippets_loaded and not self._snippet_pending)

    def _load_snippet(self, item):
        self.text.setPlainText(item["text"])
        self._notify(f"已载入「{item['label']}」")

    def _add_snippet(self):
        text = self.text.toPlainText().strip()
        if not text:
            self._notify("先输入要保存的文字")
            return
        if not self._snippets_loaded:
            return
        with self._editing("reading"):
            label, accepted = QInputDialog.getText(
                self, "存为常用", "名称", QLineEdit.EchoMode.Normal, _shorten(text.splitlines()[0], 16)
            )
        if accepted and label.strip():
            self._save_snippets([*self._snippets, {"label": label.strip(), "text": text}], "已存为常用文本")

    def _delete_snippet(self, index):
        item = self._snippets[index]
        with self._editing("reading"):
            answer = QMessageBox.question(self, "删除常用文本", f"删除「{item['label']}」？")
        if answer == QMessageBox.StandardButton.Yes and index < len(self._snippets) and self._snippets[index] is item:
            self._save_snippets([entry for i, entry in enumerate(self._snippets) if i != index],
                                f"已删除「{item['label']}」")

    def _render_hooks(self, entries):
        projects = [item["project"] for item in entries]
        if projects != self._hook_projects:
            self._hook_projects = projects
            self.hook_switches = {}
            while self.hook_box.count():
                row = self.hook_box.takeAt(0).widget()
                row.hide()
                row.deleteLater()
            for project in projects:
                path = Path(project)
                name = path.name or project
                switch = _Switch(f"{name} 自动朗读")
                switch.clicked.connect(lambda checked, project=project: self._toggle_project_hook(project, checked))
                row = QWidget()
                row.setToolTip(project)
                layout = QHBoxLayout(row)
                layout.setContentsMargins(0, 0, 0, 0)
                layout.setSpacing(12)
                column = QVBoxLayout()
                column.setSpacing(1)
                column.addWidget(_label(name, "rowTitle"))
                column.addWidget(_ElidedLabel(str(path.parent) if path.name else "", "caption"))
                layout.addLayout(column, 1)
                layout.addWidget(switch, 0, Qt.AlignmentFlag.AlignVCenter)
                self.hook_box.addWidget(row)
                self.hook_switches[project] = switch
        for item in entries:
            self.hook_switches[item["project"]].setChecked(bool(item["enabled"]))
        self.hook_empty.setVisible(not projects)

    def start(self, request):
        if self.worker is not None:
            return
        self.notice.hide()
        self.action = request["action"]
        worker = self.worker = QProcess(self)
        isolate_access(worker)
        worker.finished.connect(lambda *_: self._finish(worker))
        worker.errorOccurred.connect(lambda error: self._error(worker, error))
        self._refresh()
        worker.start(sys.executable, ["-B", "-m", "voice.worker"])
        if self.worker is worker:
            worker.write(json.dumps(request).encode())
            worker.closeWriteChannel()

    def _error(self, worker, error):
        if error == QProcess.ProcessError.FailedToStart:
            self._finish(worker)

    def _finish(self, worker):
        if worker is not self.worker:
            return
        self.worker = None
        try:
            response = json.loads(bytes(worker.readAllStandardOutput()))
            if "error" in response:
                message = response["error"]
            elif self.action == "transcribe":
                self.dictation.clear_retry()
                self.transcript.setPlainText(response["result"])
                message = "转录完成"
            else:
                message = response["result"]
        except (ValueError, TypeError, KeyError):
            message = "语音任务未正常完成，请检查插件和运行环境。"
        self.action = None
        worker.deleteLater()
        self._notify(message)
        self._resume_config()

    def read_aloud(self):
        if self.read.isEnabled():
            self._read(self.text.toPlainText())

    def _read(self, text):
        if self._tts_unloaded:
            self._notify(f"语音合成{self._idle_label('tts')}，请先点击加载。")
        elif not self.action and self.tts.currentData() and not self.mute.isChecked():
            self._request("read", text=text.strip())
        else:
            self._notify("请确认已启用语音、取消静音并结束当前任务。")

    def _record(self):
        if self.action == "record":
            self._capture_ending = True
            self.service.control("finish")
            self._refresh()
        elif not self.action:
            self._request("record")

    def _choose_file(self):
        path = QFileDialog.getOpenFileName(self, "选择音频", "", "WAV 音频 (*.wav)")[0]
        if path:
            self._request("transcribe", path=path)

    def _levels(self):
        self.service.control("levels", volume=self.volume.slider.value(), speed=self.rate.slider.value())
        self.service.bridge_control("levels", volume=self.volume.slider.value(), speed=self.rate.slider.value())

    def _mute(self, checked, *, persist=True):
        self.service.bridge_control("mute", muted=checked)
        if checked:
            if self.action == "read":
                self.service.stop()
            elif self.action in ("live", "chat", "connect"):
                self.service.control("mute", muted=True)
            if self.background:
                self.background.clear()
        elif self.action in ("live", "chat", "connect"):
            self.service.control("mute", muted=False)
        if persist:
            self._store({"muted": checked}, "本次静音设置只在当前窗口生效，未能保存。")
        self._refresh()

    def _new_chat(self):
        if self.action == "live" and self.desktop_controls.state:
            self.desktop_controls.new_session()
            return
        if self.action:
            self._notify("请先结束当前任务再新开对话")
            return
        self.messages.clear()
        self._reply_id = None
        self._request("reset")

    def _chat_send(self):
        text = self.question.toPlainText().strip()
        if text and self.send.isEnabled():
            self.question.clear()
            if self.action == "chat":
                self._outbox.append(text)
                self._refresh()
            elif self.action == "live":
                self._typed = text
                self.service.control("submit", text=text)
                self._refresh()
            else:
                self._send_chat(text)

    def _send_chat(self, text):
        self.messages.appendPlainText("我  ·  " + text)
        self._request("chat", text=text)

    def _restore_unsent(self):
        pending = list(self._outbox)
        if self._typed:
            pending.insert(0, self._typed)
        self._outbox.clear()
        self._typed = None
        if pending:
            self.question.setPlainText("\n\n".join(filter(None, (*pending, self.question.toPlainText()))))

    def _interrupt(self):
        if self.action == "live":
            self.service.control("interrupt")
        elif self.action == "chat" and self._outbox:
            self._advance = True
            self.service.stop()
        elif not self.action and self.service.bridge is not None:
            self.service.bridge_control("interrupt")
        else:
            self.stop()

    def _live(self):
        if self.action == "live":
            self.stop()
        elif not self.action:
            self._request("live")

    def _connect(self):
        if self.service.bridge is not None:
            self.service.bridge_control("stop")
        else:
            self._request("connect")

    def restart_bridge(self):
        if self._manual_model:
            self._notify("请等待模型操作完成后再连接。")
        elif self.channel.currentData() != "discord":
            self._notify("请先选择并配置 Discord")
        elif self.service.bridge is not None:
            self._restart = True
            self.service.bridge_control("stop")
        else:
            self._connect()

    def _deliver(self):
        text = self.question.toPlainText().strip()
        if text and self.post.isEnabled():
            if self.service.bridge is not None:
                key = uuid.uuid4().hex
                self._posting = (key, text)
                self.service.bridge_control("post", text=text, post_id=key)
                self._refresh()
            else:
                self._request("deliver", text=text)

    def _request(self, action, **params):
        if self._closed or (self.action and action != "connect"):
            return
        if action == "connect" and self._manual_model:
            self._notify("请等待模型操作完成后再连接。")
            return
        if action != "connect":
            self.action = action
            self._capture_ending = False
            self._state = self._speech = ""
        if action in ("load", "unload") and params.get("kind") in self._load_labels:
            self._loading_kind = params["kind"]
            if self._loading_kind == "asr":
                self._asr_idle = None
            self._manual_model = self._loading_kind if params.get("manual_" + self._loading_kind) else None
            self._load_labels[self._loading_kind].setToolTip("")
            self._load_labels[self._loading_kind].setText("加载中…" if action == "load" else "卸载中…")
            # The runtime cancels the matching warmup in the same worker. Stopping
            # a plugin preload separately can detach the worker owning the channel.
            if action == "unload" and not self._manual_model:
                self.service.cancel_preload(self._loading_kind)
        self.notice.hide()
        audio = read_json(self.settings, "audio", {})
        settings = dict(volume=self.volume.slider.value(), speed=self.rate.slider.value(),
                        muted=self.mute.isChecked(), input=audio.get("input") or None,
                        output=audio.get("output") or None, audio=audio,
                        barge=self.barge.isChecked(), commands=self.voice_control.isChecked())
        needed = {"read": ("tts",), "transcribe": ("asr",), "record": ("asr",), "deliver": ("channel",),
                  "load": (params.get("kind"),), "chat": ("agent", "tts"),
                  "live": ("asr", "agent", "tts"), "connect": ("asr", "tts", "agent", "channel")}
        for kind in needed.get(action, ()):
            settings[kind] = self.spec(kind)
        if ("tts" in settings and "tts" in self._deferred_config
                and not self.settings.value("tts", "", type=str)):
            # The previous turn can still own the player. Do not speak queued
            # replies or attach that voice to a new connection after opting out.
            settings["tts"] = dict(name="", options={})
        if action in ("live", "connect"):
            settings["asr_choices"] = {
                name: specification(self.settings, "asr", name) for name in plugins.names("asr")
                if self.settings.contains(option_key("asr", name)) or name == self.asr.currentData()
            }
        settings.update(params)
        if (action in ("chat", "live", "connect") or params.get("manual_tts")) and (
                name := settings.get("tts", {}).get("name")):
            try:
                if skill := saved_skill(self.settings, name):
                    settings["tts_skill"] = skill.body
            except ValueError as error:
                self._notify(str(error))
        if action in ("chat", "live", "connect"):
            settings["tts_unloaded"] = self._tts_unloaded
            settings["tts_unconfirmed"] = self._tts_unconfirmed
        if action == "live":
            self._edited_during_session.clear()
            self.agent_choices.separate = False
        if action == "live" and settings["agent"].get("name") == "cli":
            settings["cli_presets"] = cli_presets(self.settings)
        if action == "connect":
            settings["asr_unloaded"] = self._asr_unloaded
            channel = settings["channel"]
            self._bridge_discord = dict(channel["options"]) if channel["name"] == "discord" else None
            self._bridge_plugin = None
            if (channel["name"] and channel["name"] != "discord" and settings["agent"]["name"]
                    and configuration.values(self.settings, "channel_access." + channel["name"])["extensions"]):
                self._bridge_plugin = channel
                settings["channel_extensions"] = True
            if (self._bridge_discord is not None or self._bridge_plugin is not None) and settings["agent"]["name"]:
                from .addons import installed
                settings.update(extensions=installed(self.settings), profile_name=configuration.profile_name())
            if settings["agent"].get("name") == "cli":
                from .preferences import saved_codex_window
                # A channel can select Codex even when another CLI is active.
                if window := saved_codex_window(cli_presets(self.settings)):
                    settings["codex_window"] = window
            if (channel["name"] == "discord" and channel["options"].get("use_presets") is True
                    and settings["agent"].get("name") == "cli"):
                from .discord_settings import PROVIDERS
                # User opted into these saved programs. Only the local worker
                # receives them, never the bot or other channel plugins.
                settings["cli_presets"] = {
                    provider: {key: value for key, value in options.items() if key not in ("args", "cwd")}
                    for provider, options in cli_presets(self.settings).items() if provider in PROVIDERS
                }
            self._can_post = False
            self._channel_state = "正在连接…"
            self.service.connect_channel(**settings)
        else:
            self.service.request(action, **settings)
        self._refresh()

    def _remember_channel_choices(self, fields):
        snapshot = self._bridge_discord
        if (not snapshot or snapshot.get("shared_models") is not True or not isinstance(fields, dict)
                or not fields.keys() <= {"panel_provider", "panel_models", "profile_efforts"}
                or not all(isinstance(value, str) for value in fields.values())):
            return
        key = option_key("channel", "discord")
        current = read_json(self.settings, key, {})
        if (current != snapshot or any(dialog.isVisible() and dialog.kind == "channel"
                                       for dialog in self.findChildren(OptionsDialog))):
            self._notify("面板选择已在当前频道生效。Discord 配置正在编辑或已更新，本次未覆盖保存。")
            return
        current.update(fields)
        try:
            configuration.validate_group("channel.discord", current)
        except ValueError as error:
            self._notify(f"已切换，未保存频道选择。{error}")
            return
        if self._store({key: json.dumps(current, ensure_ascii=False)}, "频道设置无法写入，本次选择只在连接期间生效。"):
            self._bridge_discord = current

    def _remember_extension_settings(self, name, fields):
        from .extension_host import LIVE_EXTENSION_FIELDS

        if (not isinstance(name, str) or name not in plugins.names("extension")
                or not isinstance(fields, dict) or not fields):
            return
        allowed = LIVE_EXTENSION_FIELDS.get(name, frozenset())
        if not fields.keys() <= allowed:
            return
        if any(dialog.isVisible() and dialog.kind == "extension" and dialog.name == name
               for dialog in self.findChildren(OptionsDialog)):
            self._notify("陪看间隔已在当前会话生效。扩展配置正在编辑，本次未覆盖保存。")
            return
        self._save_extension_fields(name, fields, live=True)

    def _remember_channel_toggles(self, options):
        if not (self.channel_controls.state or {}).get("realtime", True):
            return
        if not isinstance(options, dict) or not isinstance(options.get("barge"), bool):
            return
        barge = options["barge"]
        if not self._store({"barge": barge}, "插话打断开关已在本次会话生效，未能保存。"):
            return
        self.barge.setChecked(barge)
        self._configure()

    def _channel_event(self, event):
        if self._closed:
            return
        kind = event["event"]
        if kind in ("done", "stopped", "error"):
            note = event.get("text") or "渠道已断开"
            if self.agent_choices.editing_model(self.channel_controls):
                note += "。频道模型草稿未提交，请重新选择。"
            self.channel_controls.clear()
            self._bridge_discord = None
            self._bridge_plugin = None
            self._channel_state = ""
            self._can_post = False
            if self._posting:
                self._posting = None
                note += "。发送结果尚未确认，请先核对原频道。"
            self._notify(note)
            if getattr(self, "_restart", False):
                def reconnect():
                    self._restart = False
                    self._connect()
                QTimer.singleShot(0, self, reconnect)
        elif kind == "controls":
            self.channel_controls.render(event, shared=(self._bridge_discord or {}).get("shared_models") is True)
            if (event.get("listening") and self._loading_kind != "asr" and not self._asr_unconfirmed
                    and not self._asr_idle):
                self._asr_unloaded = False
                if event.get("asr_engine") == self.asr.currentData():
                    self._model_states["asr"] = "ready"
                self._load_labels["asr"].setText(
                    "已就绪" if event.get("asr_engine") == self.asr.currentData() else "频道另选模型")
        elif kind == "channel_settings":
            self._remember_channel_choices(event.get("fields"))
        elif kind == "extension_settings":
            self._remember_extension_settings(event.get("extension"), event.get("fields"))
        elif kind == "settings":
            self._remember_channel_toggles(event.get("options"))
        elif kind == "ready_channel":
            self._can_post = bool(event.get("can_post"))
        elif kind == "post":
            if self._posting and event.get("post_id") == self._posting[0]:
                if event.get("delivered") and self.question.toPlainText().strip() == self._posting[1]:
                    self.question.clear()
                self._posting = None
                self._notify(event["text"])
        elif kind == "state":
            self._channel_state = event["text"]
        elif kind == "transcript":
            self.channel_messages.appendPlainText("用户  ·  " + event["text"])
        elif kind == "reply":
            if getattr(self, "_channel_reply", None) != event["turn"]:
                self._channel_reply = event["turn"]
                self.channel_messages.show()
                self.channel_messages.appendPlainText("Agent  ·  ")
            cursor = self.channel_messages.textCursor()
            cursor.movePosition(cursor.MoveOperation.End)
            cursor.insertText(event.get("text", ""))
            self.channel_messages.setTextCursor(cursor)
            self.channel_messages.ensureCursorVisible()
            return  # Appending a text delta does not change any controls.
        elif kind == "notice":
            self._notify(event["text"])
        self._refresh()

    def _event(self, event):
        if self._closed:
            return
        if event["event"] == "load_progress":
            if self.action == "load" and self._loading_kind == event["kind"] and not self._unload_after_stop:
                self._load_progress(event)
            return
        if ((event["event"] == "transcript" or event["event"] in ("done", "error") and self.service.has_asr)
                and self._loading_kind != "asr" and not self._asr_unconfirmed
                and (not self._asr_idle or event["event"] == "transcript")
                and (isinstance(event["id"], str) or self.action in ("record", "transcribe", "live"))):
            self._asr_idle = None
            self._model_states["asr"] = "ready"
            self._load_labels["asr"].setText("桌面已就绪" if self._asr_unloaded else "已就绪")
        if isinstance(event["id"], str):
            self.dictation.handle(event)
            return
        kind = event["event"]
        text = event.get("text", "")
        if kind == "controls":
            if event.get("applied") == "new_session":
                self.messages.clear()
                self._reply_id = None
            self.desktop_controls.render(event)
        elif kind == "typed":
            self._typed = None
            self.messages.appendPlainText("我  ·  " + text)
        elif kind == "transcript":
            self.dictation.clear_retry()
            self._dictation_update(text, "转录完成", False)
            self.remember(text, "转录")
            if self.action in ("live", "connect"):
                self.messages.appendPlainText("我  ·  " + text)
        elif kind == "partial":
            self.dictation.clear_retry()
            self._dictation_update(text, "识别中…", False)
        elif kind == "reply":
            cursor = self.messages.textCursor()
            cursor.movePosition(cursor.MoveOperation.End)
            if self._reply_id != event["turn"]:
                self._reply_id = event["turn"]
                cursor.insertText(("" if self.messages.document().isEmpty() else "\n") + "Agent  ·  ")
            cursor.insertText(text)
            self.messages.setTextCursor(cursor)
            self.messages.ensureCursorVisible()
            return
        elif kind == "speaking":
            if not self._preview:
                self._model_states["tts"] = "ready"
            self._speech = _shorten(text, 46)
        elif kind == "state":
            self._state = text
        elif kind == "notice":
            self._notify(text)
        elif kind == "settings":
            self._apply_spoken(event)
        elif kind in ("done", "stopped", "error"):
            editing_model = self.agent_choices.editing_model(self.desktop_controls)
            self.desktop_controls.clear()
            self._edited_during_session.clear()
            if event.get("partial"):
                self.dictation.clear_retry()
                self._dictation_update(event["partial"], "前段转录，未发送", False)
                self.remember(event["partial"], "前段转录")
            if self._preview and kind == "done" and text == "朗读完成":
                key, options = self._preview
                if self._store({key: json.dumps(options, ensure_ascii=False)}, failure=None):
                    if "idle_minutes" in options:
                        self.service.set_idle_minutes("tts", unquote(key.split("/", 2)[-1]), options["idle_minutes"])
                    if key == option_key("tts", "breeze"):
                        self._sync_breeze()
                    text = "试听完成，声音已保存"
                else:
                    text = "试听完成，无法保存音色。请检查配置目录后重试。"
            if self._setup_options is not None:
                saved, self._setup_options = self._setup_options, None
                if kind == "done":
                    key = option_key("asr", "qwen3_asr")
                    if self._store({key: json.dumps(saved, ensure_ascii=False), "asr": "qwen3_asr"}, failure=None):
                        self.asr.setCurrentIndex(self.asr.findData("qwen3_asr"))
                        self._configure()
                        text = "听写已就绪。按右 Alt 开始。" if self.hotkey.isChecked() else "本地识别已就绪。"
                    else:
                        kind = "error"
                        text = "模型已通过加载测试，设置未能保存。仍使用原来的识别选项。"
            self._preview = None
            action, self.action = self.action, None
            self._capture_ending = False
            if action == "read" and kind == "done":
                self._model_states["tts"] = "ready"
            manual, self._manual_model = self._manual_model, None
            if manual == "asr":
                previous, self._asr_selection_before = self._asr_selection_before, None
                if kind == "done" or event.get("asr_unloaded") is True:
                    self._asr_unloaded = event.get("asr_unloaded", action == "unload")
                    self._asr_unconfirmed = bool(event.get("asr_unconfirmed"))
                elif previous is not None and (event.get("asr_unloaded") is False or event.get("asr_unchanged")):
                    # A real capture or probe refused the switch. Keep the
                    # next dictation on that same model until the user retries.
                    if self._store({"asr": previous}, failure=None):
                        self.asr.setCurrentIndex(self.asr.findData(previous))
                        self._configure()
                    else:
                        text += " 频道仍使用原模型，未能恢复桌面选择。"
            if manual == "tts":
                if kind == "done":
                    self._tts_unloaded = bool(self.tts.currentData() and event.get("tts_unloaded", action == "unload"))
                    self._tts_unconfirmed = False
                elif event.get("tts_unconfirmed") or (kind == "error" and action == "unload"):
                    self._tts_unloaded = self._tts_unconfirmed = True
                elif event.get("tts_unloaded") is True:
                    self._tts_unloaded = True
                if self._tts_unloaded and self.background:
                    self.background.clear()
            if self._loading_kind:
                state = "ready" if action == "load" else "on_demand"
                if event.get("idle_release_failed"):
                    state = "unconfirmed"
                elif kind != "done":
                    state = "failed" if kind == "error" else "on_demand"
                self._model_states[self._loading_kind] = state
                label = self._idle_label(self._loading_kind)
                if event.get("idle_release_failed"):
                    label = "空闲释放未确认"
                    if self._loading_kind == "asr":
                        self._asr_idle = self.asr.currentData()
                elif kind == "done" and not (self._loading_kind == "tts" and self._tts_unconfirmed):
                    label = "已就绪" if action == "load" else text
                elif (manual == "tts" and kind == "error" and action == "load"
                      and not self._tts_unconfirmed and not event.get("tts_unloaded")):
                    label = "加载失败"
                    self._load_labels["tts"].setToolTip(text)
                elif manual == "asr" and kind == "error" and not self._asr_unconfirmed:
                    if event.get("asr_unloaded") is False or event.get("asr_unchanged"):
                        label = "原模型使用中"
                    elif action == "load":
                        label = "加载失败"
                self._load_labels[self._loading_kind].setText(label)
                self._loading_kind = None
            self._speech = self._state = ""
            if self._unload_after_stop:
                pending, self._unload_after_stop = self._unload_after_stop, None
                self._model_button("unload", pending)
                return
            advance, self._advance = self._advance, False
            if action == "chat" and self._outbox and (kind == "done" or (advance and kind == "stopped")):
                self._send_chat(self._outbox.popleft())
            else:
                self._restore_unsent()
                note = "已停止" if kind == "stopped" else text
                if editing_model:
                    note += "。桌面实时对话的模型草稿未提交，请重新选择。"
                self._notify(note)
                self._load_pending_model()
                self._resume_config()
        self._refresh()

    def _apply_spoken(self, event):
        updates = event["options"]
        # A live worker has its own snapshot. Late session updates must not
        # replace settings explicitly saved for the next session.
        saved = self._edited_during_session
        draft = configuration.Draft(self.settings)
        for kind in ("agent", "channel", "asr"):
            if kind in updates:
                name = updates[kind]["name"]
                if self._default_edited(kind, name):
                    continue
                if getattr(self, kind).findData(name) >= 0:
                    draft.setValue(kind, name)
                    if kind == "agent" and name == "cli":
                        save_cli(draft, updates[kind]["options"])
                    else:
                        draft.save(option_key(kind, name), updates[kind]["options"])
        if "audio" in updates and "audio" not in saved:
            draft.save("audio", updates["audio"])
        if "barge" in updates and "barge" not in saved:
            draft.setValue("barge", updates["barge"])
        if not self._store(draft.pending, "语音调整只在本次会话生效，未能保存。"):
            return
        for kind in ("agent", "channel", "asr"):
            if kind in draft.pending:
                combo = getattr(self, kind)
                combo.setCurrentIndex(combo.findData(draft.pending[kind]))
        if "barge" in draft.pending:
            self.barge.setChecked(draft.pending["barge"])
        if "agent" in draft.pending:
            self._refresh_choices()
        self._configure()

    def _dictation_update(self, text, note, retryable):
        if text:
            self.transcript.setPlainText(text)
        self.transcript_note.setText(note)
        self.retry.setVisible(retryable)
        self._refresh()

    def remember(self, text, note):
        self._recent.insert(0, (text, note, time.strftime("%H:%M:%S"), None))
        self._refresh()

    def tag_recent(self, key):
        if self._recent and self._recent[0][3] is None:
            saved, note, stamp, _ = self._recent[0]
            self._recent[0] = (saved, note, stamp, key)

    def update_recent(self, key, note):
        for index, (saved, _, stamp, saved_key) in enumerate(self._recent):
            if saved_key == key:
                self._recent[index] = (saved, note, stamp, saved_key)
                break
        self._refresh()

    def _history(self):
        snapshot = tuple(self._recent)
        choices = [f"{i + 1} · {stamp} · {_shorten(t, 28)}  [{_shorten(n, 16)}]"
                   for i, (t, n, stamp, _) in enumerate(snapshot)]
        if choices:
            self.dictation.clear_unseen_held()
            item, ok = QInputDialog.getItem(self, "本次运行的转录", "选择要查看的转录", choices, 0, False)
            if ok:
                text, note, _, saved_key = snapshot[choices.index(item)]
                retryable = self.dictation.can_retry_key(saved_key)
                if not retryable:
                    self.dictation.clear_retry()
                self._dictation_update(text, note, retryable)

    def _refresh(self):
        if not hasattr(self, "dictation") or self._closed:
            return
        busy = bool(self.action)
        pending = bool(self.dictation.sessions)
        recording = bool(self.dictation.recording)
        speech = bool(self.tts.currentData())
        muted = speech and self.mute.isChecked()
        voice = speech and not muted and not self._tts_unloaded
        if not speech and self.pages.currentIndex() == self._page_keys.index("reader"):
            self.show_page("home")
        self.nav.buttons["reader"].setVisible(speech)
        self.playback_card.setVisible(speech)
        retry_tts = self._tts_unconfirmed or self._manual_model == "tts"
        self.tts_card.setVisible(speech or retry_tts or self._has_tts_plugin
                                 or self.settings.value("ui/tts_used", False, type=bool))
        self.tts_details.setVisible(speech)
        config, load, unload = self._picker_widgets["tts"]
        config.setVisible(speech)
        load.setVisible(speech)
        unload.setVisible(speech or retry_tts)
        self._load_labels["tts"].setVisible(speech or retry_tts)
        self.skill_button.setEnabled(speech and self._manual_model != "tts" and "tts" not in self._deferred_config)
        self.narration_card.setVisible(speech)
        self.barge_row.setVisible(speech)
        self.cancel_task.setVisible(not speech and (busy or pending))
        self.add_features.setVisible(not speech or self.has_manager)
        self.add_features.setText("管理插件…" if speech else "添加功能…")
        self.add_features.setEnabled(speech or not (busy or pending))
        asr = bool(self.asr.currentData())
        agent = bool(self.agent.currentData())
        channel = bool(self.channel.currentData())
        connected = self.service.bridge is not None
        text = self.text.toPlainText().strip()
        question = bool(self.question.toPlainText().strip())
        self.read_count.setText(f"{len(text)} 字" if text else "")
        self.save_snippet.setEnabled(bool(text))
        self.read.setEnabled(not busy and voice and bool(text))
        self.copy.setEnabled(not self.transcript.document().isEmpty())
        self.history.setEnabled(bool(self._recent))
        self.history.setText(f"历史 ({len(self._recent)})" if self._recent else "历史")
        self.open_file.setEnabled(asr and not busy and not pending)
        self.record.setEnabled(asr and not pending and (not busy or self.action == "record") and not self._capture_ending)
        self.record.setText("结束录音" if self.action == "record" else "开始录音")
        self.quick_asr.setVisible(not asr)
        self.quick_agent.setVisible(not asr)
        for button in (self.quick_asr, self.setup_asr):
            button.setEnabled(not busy and not pending and not self._choosing_model and not self._pending_model)
        self.stop_button.setEnabled(busy or pending or connected)
        self.stop_button.setText("停止任务  (Esc)" if busy or pending else "停止播报  (Alt + 反引号)")
        self.cancel.setEnabled(busy or pending)
        can_send = not busy or self.action == "chat" or (self.action == "live" and bool(self._state))
        self.send.setEnabled(can_send and not self._typed and agent and question and not pending)
        self.send.setText("排队" if self.action == "chat" else "发送")
        self.send.setToolTip("实时对话中发送文字会打断当前回复" if self.action == "live" else "Ctrl+Enter")
        self.interrupt.setToolTip("跳到下一条排队消息" if self._outbox else "打断当前回复")
        self.live.setEnabled((self.action == "live" or not busy) and not pending and agent and asr)
        self.live.setText("结束对话" if self.action == "live" else "实时对话")
        self.commit_speech.setVisible(self.action == "live")
        self.interrupt.setEnabled(connected or self.action in ("chat", "live", "read"))
        self.connect_channel.setEnabled(not self._manual_model and (connected or (channel and self.action != "deliver")))
        self.connect_channel.setText("断开连接" if connected else "连接")
        self.post.setEnabled(channel and question and not self._posting and
                             ((not connected and not busy and not pending) or (connected and self._can_post)))
        self.post.setVisible(not connected or self._can_post)
        self.post.setText("发送中…" if self._posting else ("发送到默认文字频道" if connected else "发送输入框文字到渠道"))
        self.chat_hint.setText(self._state or (f"{self.agent.currentText()} · " +
                               (self.tts.currentText() if voice else "仅文字回复") if agent else "请在设置中选择对话引擎"))
        if self._outbox:
            self.chat_hint.setText(f"{self.chat_hint.text()} · {len(self._outbox)} 条排队中")
        self.channel_hint.setText(self._channel_state or (self.channel.currentText() if channel else "连接渠道后可在其他应用中对话"))
        self.channel_messages.setVisible(connected or not self.channel_messages.document().isEmpty())
        for key, widgets in self._picker_widgets.items():
            picker = getattr(self, key)
            editable = not busy and not pending and not (connected and key == "channel")
            picker.setEnabled(editable)
            for button in widgets:
                unload = key in ("asr", "tts") and button is widgets[-1]
                retry = (key == "asr" and self._asr_unconfirmed) or (key == "tts" and self._tts_unconfirmed)
                cancel_load = unload and self.action == "load" and self._manual_model == key and not self._unload_after_stop
                button.setEnabled((editable and (bool(picker.currentData()) or (unload and (connected or retry)))) or cancel_load)
        self.agent_choices.set_defaults_enabled((not busy or self.action == "live") and not pending)
        self.direct.setEnabled(not pending)
        for control in (self.hotkey, self.hold, self.global_stop, self.audio_options, self.voice_control, self.barge):
            control.setEnabled(not pending and not busy)
        self.hold.setEnabled(self.hotkey.isChecked() and not busy and not pending)
        label = self.tts.currentText() if speech else ""
        if self._tts_unloaded:
            label = f"语音合成{self._idle_label('tts')} · 加载后恢复播报"
        elif muted:
            label = "已静音"
        self.engine_label.setText(label)
        state = {"read": "正在朗读", "transcribe": "正在转录", "chat": "对话中", "load": "加载中",
                 "record": "正在转录" if self._capture_ending else "录音中", "unload": "卸载中",
                 "live": "实时对话", "connect": "渠道连接中", "deliver": "发送中", "reset": "新开对话"}.get(self.action)
        if pending:
            state = "录音中" if recording else "正在转录"
        if not speech and state:
            hint = self._state or state
        elif not asr:
            hint = "选择已有模型或下载一个本地模型，即可开始听写。"
        elif not self.hotkey.isChecked():
            hint = self.asr.currentText() + " · 可录音或导入 WAV 文件。"
        else:
            gesture = "按住右 Alt 说话，松开结束。" if self.hold.isChecked() else "按右 Alt 开始听写，再按一次结束。"
            hint = self.asr.currentText() + " · " + gesture
        self.hint.setText(hint)
        self.status.setText(self._speech or self._state or state or label)
        self.pill.setText(state or ("已静音" if muted else "就绪"))
        tone = "live" if state else ("warn" if muted else "ok")
        if self.pill.property("tone") != tone:
            self.pill.setProperty("tone", tone)
            self.pill.style().polish(self.pill)
        if self.background:
            self.background.available = voice and not busy and not pending and not self._choosing_model and not self._pending_model

    def _notify(self, message):
        self.notice.setText(_shorten(message or "", 220))
        self.notice.setToolTip(message or "")
        self.notice.setVisible(bool(message))
        self.notice_timer.start(7000)
        self._refresh()

    def stop(self):
        self._advance = False
        if self.background:
            self.background.clear()
        if self.service.bridge is not None and not self.action and not self.dictation.sessions:
            self.service.bridge_control("interrupt")
        if self.dictation.sessions:
            self.dictation.cancel()
            self._notify("已取消听写")
        if self.worker is not None:
            worker, self.worker = self.worker, None
            self.action = None
            worker.kill()
            worker.waitForFinished(1000)
            worker.deleteLater()
            self._notify("已停止")
            self._resume_config()
        else:
            self.service.stop()

    @Slot()
    def raise_panel(self):
        if self._closed:
            return
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def enable_desktop(self):
        self._tts_unloaded = os.environ.pop("VOICE_START_WITHOUT_TTS", "") == "1"
        self.background = Background(self)
        self._refresh()
        self._preload()
        name = self.channel.currentData()
        auto = self.auto_connect_discord if name == "discord" else self.auto_connect_plugin
        if name and auto.isChecked() and self.service.bridge is None:
            try:
                self._request("connect")
            except Exception as error:
                self._channel_state = ""
                self._bridge_discord = None
                self._bridge_plugin = None
                self._notify(f"{self.channel.currentText()} 自动连接失败，请检查渠道配置后重试。{error}")

    def lifecycle_blockers(self):
        """GUI-thread snapshot. Never export editor contents or worker messages."""
        if self._closed:
            return ["closing"]
        watcher = self.background and self.background.watcher
        voice_enabled = bool(self.tts.currentData()) and not self.mute.isChecked() and not self._tts_unloaded
        checks = {
            "recording": self.dictation.recording is not None or self.action == "record",
            "dictation": self.dictation.sessions or self.dictation.delivering or self._capture_ending,
            "retry": self.dictation._has_retryable(),
            "draft": not self.question.document().isEmpty() or not self.text.document().isEmpty(),
            "outbox": self._typed or self._posting or self._outbox or self._advance,
            "editing": (self._editing_groups or QApplication.activeModalWidget() or QApplication.activePopupWidget()
                        or any(d.isVisible() for d in QApplication.topLevelWidgets() if isinstance(d, QDialog))
                        or any(f.slider.isSliderDown() or f.timer.isActive() for f in (self.rate, self.volume))),
            "model_edit": (self.agent_choices._drafts or self._choosing_model or self._pending_model
                           or self._setup_options is not None or self._preview or self._manual_model
                           or self._loading_kind or self._unload_after_stop),
            "settings_pending": (self._deferred_config or self.desktop_controls.waiting or self.channel_controls.waiting
                                 or getattr(self, "_restart", False)),
            "conversation": self.action in ("live", "chat"),
            "playback": self._speech or self.action == "read"
                        or (watcher and watcher.blocks_exit(voice_enabled=voice_enabled)),
            "background": self._addon_windows or self.worker is not None or self.action,
        }
        return [key for key, active in checks.items() if active]

    def lifecycle_model(self, kind):
        engine = getattr(self, kind).currentData() or ""
        unloaded = getattr(self, f"_{kind}_unloaded")
        state = self._model_states.get(kind, "on_demand")
        if self._loading_kind == kind:
            state = "unloading" if self.action == "unload" or self._unload_after_stop else "loading"
        elif getattr(self, f"_{kind}_unconfirmed"):
            state = "unconfirmed"
        elif unloaded and (kind == "tts" or state != "ready"):
            state = "unloaded"
        elif not engine:
            state = "disabled"
        elif (kind == "tts" and state == "on_demand" and getattr(self.service, "_channel_voice", None)
              and plugins.same_model_spec(self.service._channel_voice, self.spec("tts"))):
            state = "ready"
        return dict(engine=engine, state=state, unloaded=unloaded)

    def restart_error(self):
        if not _tray_available():
            return "no_tray"
        # The controller deliberately drops environment-only credentials.
        from .environment import requested_keys
        if any(requested_keys(dict(action="connect", agent=self.spec("agent"), channel=self.spec("channel"))).values()):
            return "temporary_credentials"
        return None

    def shutdown(self, *, idle_exit=False):
        if self._closed:
            return
        self._closed = True
        if idle_exit:
            # Keep the event loop, mutex and status endpoint alive until every
            # worker exits on its own, including after a controller timeout.
            QApplication.instance().setQuitOnLastWindowClosed(False)
            self.setEnabled(False)
            self.hide()
        else:
            for window in list(self._addon_windows.values()):
                window.terminate()
                if not window.waitForFinished(1000):
                    window.kill()
                    window.waitForFinished(1000)
        if self.background:
            self.background.close()
        self.dictation.close()
        self.volume.timer.stop()
        self.rate.timer.stop()
        if idle_exit:
            self.service.when_idle_exited(QApplication.instance().quit)
            return
        if self.worker:
            self.stop()
        self.service.close()
        self._store({"volume": self.volume.slider.value(), "speed": self.rate.slider.value()}, failure=None)

    def closeEvent(self, event):
        if not self._closed and self.background and self.background.tray.isVisible():
            event.ignore()
            self.hide()
        else:
            self.shutdown()
            super().closeEvent(event)


def main():
    background = sys.argv[1:] == ["--background"]
    if background:
        try:
            return _run(True)
        except Exception:
            return 1
    return _run(False)


def _run(background):
    from .win_process import SingleInstance

    with SingleInstance.for_profile(configuration.profile_name()) as instance:
        if background and not instance.primary:
            return 10
        if not instance.primary and instance.raise_event_present:
            instance.request_raise()
            return 0
        app = QApplication(sys.argv)
        apply_app_theme(app)
        if not instance.primary:
            instance.close()
            QMessageBox.information(None, "Voice", "另一份 Voice 配置正在使用全局快捷键。"
                                    "请从系统托盘退出那一份 Voice，再打开此版本。")
            return 0
        from .control import WriterBusy, panel_controller
        settings = configuration.user_settings()
        if background:
            from .lifecycle import owner_id
            if os.environ.pop("VOICE_EXPECTED_OWNER", None) not in (None, owner_id(settings)):
                return 11
            if not _tray_available():
                return 12
        try:
            with panel_controller(settings) as host:
                if background and (host is None or not host.available):
                    return 13
                return _show_panel(app, instance, settings, host, background=background)
        except WriterBusy as error:
            if background:
                return 13
            QMessageBox.information(None, "Voice", str(error))
            return 0


def _watch_raise(panel, instance):
    from PySide6.QtCore import QWinEventNotifier
    from shiboken6 import VoidPtr

    # The PySide6 HANDLE constructor needs a pointer wrapper even though the
    # type stub advertises an int. The native wait consumes the auto-reset event.
    notifier = QWinEventNotifier(VoidPtr(instance.raise_handle), panel)
    notifier.activated.connect(panel.raise_panel)
    return notifier


def _tray_available(panel=None):
    return QSystemTrayIcon.isSystemTrayAvailable() and (panel is None or panel.background.tray.isVisible())


def _show_panel(app, instance, settings, host, *, background=False):
    deadline = float(os.environ.pop("VOICE_START_DEADLINE", "inf")) if background else None
    panel = VoicePanel(settings)
    if host is not None:
        host.panel = panel
    if host is None or not host.available:
        panel._notify("实时设置接口暂不可用。仍可在面板中操作，或退出后使用 VoiceCtl。")
    app.aboutToQuit.connect(panel.shutdown)
    if background:
        app.setQuitOnLastWindowClosed(False)
        if time.monotonic() >= deadline:
            panel.shutdown()
            return 14
    panel.enable_desktop()
    notifier = _watch_raise(panel, instance)
    try:
        if background:
            if time.monotonic() >= deadline:
                return 14
            if not _tray_available(panel):
                return 12
        else:
            panel.show()
        return app.exec()
    finally:
        notifier.setEnabled(False)
        panel.shutdown()
