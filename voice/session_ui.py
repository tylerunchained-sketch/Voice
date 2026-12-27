"""Session controls for a live desktop conversation or an active channel."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QVBoxLayout

from .plugins import label
from .widgets import _button, _caption, _combo, _fill_combo, _label, _row, _Segmented, _Switch


PROVIDERS = {"codex": "Codex", "agy": "Antigravity", "claude": "Claude Code", "custom": "自定义程序"}
EFFORTS = (("", "默认"), ("low", "低"), ("medium", "中"), ("high", "高"), ("xhigh", "极高"))


class SessionControls(QFrame):
    """Only explicit user gestures send changes. Server snapshots never do."""

    def __init__(self, title, send, notify):
        super().__init__(objectName="card")
        self.send, self.notify = send, notify
        self.state = self._pressed = None
        self._waiting = False
        body = QVBoxLayout(self)
        body.setContentsMargins(16, 14, 16, 16)
        body.setSpacing(8)
        self.reset = _button("新开对话", lambda: self.change("new_session", True), "ghost")
        self.reset.pressed.connect(self._remember)
        header = _label(title, "cardTitle")
        _row(body, header, self.reset, expand=header)
        self.status = _caption()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        body.addWidget(self.status)
        self.profile = self._choice(body, "频道", "profile_id")
        self.provider = self._choice(body, "后端", "provider")
        self.model = self._choice(body, "模型", "model")
        self.model.setEditable(True)
        self.model.setInsertPolicy(self.model.InsertPolicy.NoInsert)
        self.model.lineEdit().setPlaceholderText("默认模型 · 输入 ID 后按回车")
        self.model.lineEdit().returnPressed.connect(lambda: self.change("model", self.model.currentText().strip()))
        self.effort = _Segmented(EFFORTS, lambda choice: self.change("effort", choice))
        self.effort.group.buttonPressed.connect(self._remember)
        self._labeled(body, "思考", self.effort.widget)
        self.asr = self._choice(body, "识别", "asr_engine")
        self.asr.setPlaceholderText("未启用识别")
        self.barge = _Switch("插话打断")
        self.outdoor = _Switch("户外模式")
        for switch, field in ((self.barge, "barge"), (self.outdoor, "outdoor_enabled")):
            switch.pressed.connect(self._remember)
            switch.clicked.connect(lambda checked, name=field: self.change(name, checked))
        self.voice_row = QFrame()
        bar = QVBoxLayout(self.voice_row)
        bar.setContentsMargins(0, 2, 0, 0)
        self.barge_label = _label("插话打断")
        _row(bar, self.barge_label, self.barge, _label("户外模式"), self.outdoor)
        body.addWidget(self.voice_row)
        self.hide()

    @staticmethod
    def _labeled(layout, title, widget):
        frame = QFrame()
        row = QVBoxLayout(frame)
        row.setContentsMargins(0, 0, 0, 0)
        text = _label(title, "caption")
        text.setFixedWidth(34)
        widget.setAccessibleName(title)
        _row(row, text, widget, expand=widget)
        layout.addWidget(frame)

    def _choice(self, layout, title, name):
        combo = _combo(lambda value: self.change(name, value))
        self._labeled(layout, title, combo)
        return combo

    def _remember(self):
        self._pressed = self.state

    @property
    def waiting(self):
        return self._waiting

    def external_change(self, field, value):
        self._pressed = None
        self.change(field, value)

    def new_session(self):
        self.external_change("new_session", True)

    def change(self, field, value):
        if not self.state or self._waiting:
            return
        pressed, self._pressed = self._pressed, None
        if field in ("new_session", "barge", "outdoor_enabled", "effort") and pressed and pressed is not self.state:
            self.render(self.state)
            self.notify("会话已更换，请在当前频道重新选择。")
            return
        if field in ("profile_id", "provider"):
            current = self.state["scope"]["profile" if field == "profile_id" else "provider"]
        else:
            current = self.state.get(field)
        if value == current:
            return
        self._waiting = True
        self.status.setText("正在更新会话…")
        self.setEnabled(False)
        self.send(self.state["id"], scope=self.state["scope"], field=field, value=value)

    def clear(self):
        self.state = self._pressed = None
        self._waiting = False
        self.hide()

    def render(self, state):
        for combo in (self.profile, self.model, self.provider, self.asr):
            if combo.view().isVisible():
                combo.hidePopup()
        self.state = state
        self._waiting = False
        self.setEnabled(True)
        scope = state["scope"]
        profile, provider = scope["profile"], scope["provider"]
        voice = state["voice"]
        agent = state["agent"]
        configurable = agent in ("cli", "chat_api")
        self.reset.setVisible(bool(agent))
        self.profile.parentWidget().setVisible(len(state["profiles"]) > 1)
        labels = state.get("profile_labels", {})
        _fill_combo(self.profile, [(labels.get(p) or ("默认频道" if p == "default" else p), p)
                                   for p in state["profiles"]], profile)
        self.provider.parentWidget().setVisible(agent == "cli")
        _fill_combo(self.provider, [(title, p) for p, title in PROVIDERS.items()
                                    if p != "custom" or provider == p or state.get("has_custom")], provider)
        self.model.parentWidget().setVisible(configurable)
        models = [(name, name) for name in state["models"]]
        if agent == "cli":
            models.insert(0, ("", ""))
        _fill_combo(self.model, models, state["model"])
        self.model.setEditText(state["model"])
        self.model.setToolTip("选择已配置的模型，或输入模型 ID 后按回车")
        self.effort.widget.parentWidget().setVisible(configurable)
        self.effort.update(state["effort"])
        self.asr.parentWidget().setVisible(voice and bool(state["asr_choices"]))
        choices = [(label("asr", name), name) for name in state["asr_choices"]]
        _fill_combo(self.asr, choices, state["asr_engine"])
        self.voice_row.setVisible(voice)
        self.barge_label.setVisible(state["tts"])
        self.barge.setVisible(state["tts"])
        self.barge.setChecked(state["barge"])
        self.outdoor.setChecked(state["outdoor_enabled"])
        summary = [label("agent", agent) if agent else "仅接收"]
        if voice:
            summary.append("识别已就绪" if state["listening"] else "识别未启用")
            if state["tts"]:
                summary.append("合成已就绪")
        self.status.setText(" · ".join(summary))
        self.show()


class AgentChoices(QFrame):
    """Edit defaults before a conversation. Live cards have their own revision and target."""
    def __init__(self, change):
        super().__init__()
        body = QVBoxLayout(self)
        body.setContentsMargins(0, 6, 0, 0)
        body.setSpacing(6)
        self.provider = _combo(lambda value: change("provider", value))
        SessionControls._labeled(body, "后端", self.provider)
        self.model = _combo(lambda value: change("model", value))
        self.model.setEditable(True)
        self.model.setInsertPolicy(self.model.InsertPolicy.NoInsert)
        self.model.lineEdit().setPlaceholderText("默认模型 · 输入 ID 后按回车")
        self.model.lineEdit().returnPressed.connect(lambda: change("model", self.model.currentText().strip()))
        SessionControls._labeled(body, "模型", self.model)
        self.effort = _Segmented(EFFORTS, lambda value: change("effort", value))
        SessionControls._labeled(body, "思考", self.effort.widget)
        body.addWidget(_caption("新会话使用以上设置。切换后端时，各自保存程序、模型和思考等级。"))

    def render(self, spec, presets):
        name = spec["name"]
        self.setVisible(name in ("cli", "chat_api"))
        options = spec["options"]
        provider = options.get("provider") or "codex"
        self.provider.parentWidget().setVisible(name == "cli")
        _fill_combo(self.provider, [(label, key) for key, label in PROVIDERS.items()
                                    if key != "custom" or key == provider or key in presets], provider)
        selected = options.get("model", "")
        entries = [selected, *options.get("models", "").splitlines()]
        entries += [s.partition("=")[2] for s in options.get("model_aliases", "").splitlines()]
        choices = [("", "")] if name == "cli" else []
        choices.extend((m, m) for m in dict.fromkeys(x.strip() for x in entries if x.strip()))
        _fill_combo(self.model, choices, selected)
        self.model.setEditText(selected)
        self.model.setToolTip("选择模型，或输入模型 ID 后按回车")
        self.effort.update(options.get("effort", ""))
