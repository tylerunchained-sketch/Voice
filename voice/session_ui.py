"""One conversation editor, with independent targets for live controls and defaults."""
from PySide6.QtCore import QEvent, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import QFrame, QLineEdit, QVBoxLayout

from .plugins import label
from .widgets import _button, _caption, _combo, _fill_combo, _label, _row, _Segmented, _shorten, _Switch


PROVIDERS = {"codex": "Codex", "agy": "Antigravity", "claude": "Claude Code", "custom": "自定义程序"}
EFFORTS = (("", "默认"), ("low", "低"), ("medium", "中"), ("high", "高"), ("xhigh", "极高"))


class _ModelEdit(QLineEdit):
    def focusOutEvent(self, event):
        # An editable QComboBox otherwise activates an exact list match on blur.
        # Only Return or an explicit list selection should commit a model.
        with QSignalBlocker(self):
            super().focusOutEvent(event)


class SessionControls:
    """A target remains addressable by VoiceCtl even when the editor shows another scope."""

    def __init__(self, send, changed):
        self.send, self.changed = send, changed
        self.state = None
        self.waiting = False
        self.shared = False

    def external_change(self, field, value):
        if not self.state or self.waiting:
            return
        if field in ("barge", "outdoor_enabled") and not self.realtime_voice:
            return
        if field in ("profile_id", "provider"):
            current = self.state["scope"]["profile" if field == "profile_id" else "provider"]
        else:
            current = self.state.get(field)
        if value == current:
            return
        self.waiting = True
        self.changed(self)
        self.send(self.state["id"], scope=self.state["scope"], field=field, value=value)

    def new_session(self):
        self.external_change("new_session", True)

    @property
    def realtime_voice(self):
        return bool(self.state and self.state["voice"] and self.state.get("realtime", True))

    def clear(self):
        if self.state:
            self.render(None)

    def render(self, state, *, shared=False):
        self.state = state
        self.shared = shared
        self.waiting = False
        self.changed(self)


class ConversationSettings(QFrame):
    live_changed = Signal(bool)

    def __init__(self, picker, config, change_default, adjust_channel, adjust_desktop, notify):
        super().__init__(objectName="card")
        self.change_default, self.notify = change_default, notify
        self.channel = SessionControls(adjust_channel, self._updated)
        self.desktop = SessionControls(adjust_desktop, self._updated)
        self.current = self._pressed = None
        self._scope_popup = None
        self.connected = False
        self.defaults_enabled = True
        body = QVBoxLayout(self)
        body.setContentsMargins(16, 14, 16, 16)
        body.setSpacing(6)
        self.reset = _button("新开对话", lambda: self.change("new_session", True), "ghost")
        self.reset.pressed.connect(self._remember)
        policy = self.reset.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.reset.setSizePolicy(policy)
        header = _label("对话引擎", "cardTitle")
        _row(body, header, self.reset, expand=header)
        self.scope = _Segmented(((self.channel, "频道会话"), (self.desktop, "桌面实时"), (None, "默认值")),
                                self.select)
        self.scope.widget.setAccessibleName("调整范围")
        self.scope.widget.hide()
        body.addWidget(self.scope.widget)
        self.hint = _caption()
        body.addWidget(self.hint)
        self.engine_row = QFrame()
        self.picker = picker
        engine = QVBoxLayout(self.engine_row)
        engine.setContentsMargins(0, 0, 0, 0)
        _row(engine, picker, config, expand=picker)
        body.addWidget(self.engine_row)
        self.profile = self._choice(body, "频道", "profile_id")
        self.provider = self._choice(body, "后端", "provider")
        self.model = self._choice(body, "模型", "model")
        self.model.setLineEdit(_ModelEdit())
        self.model.setInsertPolicy(self.model.InsertPolicy.NoInsert)
        self._model_target = self._accepted_model = None
        self._drafts = {}
        edit = self.model.lineEdit()
        edit.textEdited.connect(self._edit_model)
        edit.returnPressed.connect(lambda: self.change("model", edit.text().strip()))
        self.model.installEventFilter(self)
        edit.installEventFilter(self)
        self.draft_hint = _caption()
        body.addWidget(self.draft_hint)
        self.effort = _Segmented(EFFORTS, lambda choice: self.change("effort", choice))
        self.effort.group.buttonPressed.connect(self._remember)
        self._labeled(body, "思考", self.effort.widget)
        self.asr = self._choice(body, "识别", "asr_engine")
        self.asr.setPlaceholderText("未启用识别")
        self.barge = _Switch("插话打断")
        self.barge.setToolTip("调整当前语音会话，同时保存为本机默认值。")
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
        self.status = _caption()
        self.summary = _caption()
        body.addWidget(self.status)
        body.addWidget(self.summary)
        self.default_options = QFrame()
        self.options = QVBoxLayout(self.default_options)
        self.options.setContentsMargins(0, 0, 0, 0)
        self.options.setSpacing(8)
        body.addWidget(self.default_options)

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

    @property
    def state(self):
        return self.current.state if self.current else self.defaults

    def _remember(self):
        self._pressed = self.state

    def editing_model(self, session):
        return self.current is session and self._model_target in self._drafts

    def _edit_model(self, text):
        if text == self._accepted_model:
            self._drafts.pop(self._model_target, None)
        else:
            self._drafts[self._model_target] = text
        self._show_draft()

    def _show_draft(self):
        self.draft_hint.setVisible(self._model_target in self._drafts)
        saved = self._accepted_model or ("默认模型" if self.state["agent"] == "cli" else "未设置")
        saved = self.draft_hint.fontMetrics().elidedText(saved, Qt.TextElideMode.ElideMiddle, 164)
        self.draft_hint.setText(f"当前为 {saved}。回车应用草稿，Esc 取消。")

    def eventFilter(self, obj, event):
        if obj is self._scope_popup:
            if event.type() == QEvent.Type.Hide:
                obj.removeEventFilter(self)
                # Let the combo finish activating its default choice before moving it.
                QTimer.singleShot(0, self, self._popup_closed)
            return False
        if (event.type() in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress)
                and event.key() == Qt.Key.Key_Escape and self._model_target in self._drafts
                and not self.model.view().isVisible()):
            # Only a focused draft consumes Esc. Otherwise the panel's stop shortcut applies.
            event.accept()
            if event.type() == QEvent.Type.KeyPress:
                self._drafts.pop(self._model_target)
                self.model.setEditText(self._accepted_model)
                self._show_draft()
            return True
        return super().eventFilter(obj, event)

    def _render_model(self, state):
        # Revisions also change for unrelated controls. Bind drafts to the actual
        # destination and always use the latest revision when submitting.
        scope = state["scope"]
        target = (self.current, state.get("id"), scope.get("profile"), state["agent"], scope["provider"])
        edit = self.model.lineEdit()
        same = target == self._model_target
        # A synchronous echo of our own Return is already displayed in the editor.
        changed = not same or (self._accepted_model != state["model"] and
                               (target in self._drafts or edit.text() != state["model"]))
        focused = self.model.hasFocus() or edit.hasFocus()
        with QSignalBlocker(self.model):
            if changed and focused:
                self.model.clearFocus()
            self._model_target, self._accepted_model = target, state["model"]
            models = [(name, name) for name in state["models"]]
            if state["agent"] == "cli":
                models.insert(0, ("使用后端默认模型", ""))
            cursor = edit.cursorPosition()
            _fill_combo(self.model, models, self._accepted_model)
            text = self._drafts.get(target, self._accepted_model)
            if not same or edit.text() != text:
                self.model.setEditText(text)
                if same and target in self._drafts:
                    edit.setCursorPosition(cursor)
        self._show_draft()
        if changed and focused:
            self.notify("模型或调整范围已变化，请核对后重新点选模型框。")

    def change(self, field, value):
        pressed, self._pressed = self._pressed, None
        if field in ("new_session", "barge", "outdoor_enabled", "effort") and pressed and pressed is not self.state:
            self._render()
            self.notify("会话已更换，请在当前范围重新选择。")
            return
        if field == "model":
            self._drafts.pop(self._model_target, None)
            self._show_draft()
            self.model.setEditText(value)
        if self.current:
            self.current.external_change(field, value)
        elif field in ("provider", "model", "effort"):
            self.change_default(field, value)

    def _updated(self, session):
        self._drafts = {key: text for key, text in self._drafts.items()
                        if key[0] is not session or (session.state and key[1] == session.state["id"])}
        self._sync_scopes(session)

    def _popup_closed(self):
        self._scope_popup = None
        self._sync_scopes()

    def _sync_scopes(self, session=None):
        if self._scope_popup is not None:
            return
        active = [target for target in (self.channel, self.desktop) if target.state]
        if not self.current and bool(active) != self.connected:
            # Both the scope row and the card move would detach an open popup.
            for combo in (self.picker, self.provider, self.model):
                if combo.view().isVisible():
                    self._scope_popup = combo.view()
                    self._scope_popup.installEventFilter(self)
                    return
        first = bool(active) and not self.connected
        editing = first and (session is None or self._model_target in self._drafts)
        self.scope.widget.setVisible(bool(active))
        for target in (self.channel, self.desktop):
            self.scope.buttons[target].setVisible(bool(target.state))
        if editing:
            self.scope.update(None)
            self._update_hint()
        elif first or (self.current and not self.current.state):
            self.select(active[0] if active else None)
        elif self.current and self.current is session:
            self._render()
        elif not self.current:
            self._update_hint()
        if bool(active) != self.connected:
            self.connected = bool(active)
            self.live_changed.emit(self.connected)

    def select(self, target):
        if self.current is target:
            return
        self.current = target
        self.scope.update(target)
        self._render()

    def set_defaults_enabled(self, enabled):
        self.defaults_enabled = enabled
        editable = not self.current.waiting if self.current else enabled
        for widget in (self.provider, self.model, self.effort.widget, self.profile, self.reset,
                       self.asr, self.voice_row):
            widget.setEnabled(editable)

    def render_defaults(self, spec, presets, *, separate):
        self.separate = separate
        name, options = spec["name"], spec["options"]
        provider = options.get("provider") or "codex"
        model, effort = options.get("model", ""), options.get("effort", "")
        entries = [model, *options.get("models", "").splitlines()]
        entries += [s.partition("=")[2] for s in options.get("model_aliases", "").splitlines()]
        self.defaults = dict(agent=name, scope=dict(provider=provider), has_custom="custom" in presets,
                             model=model, effort=effort,
                             models=list(dict.fromkeys(m.strip() for m in entries if m.strip())))
        if not self.current:
            self._render()
        else:
            self._default_summary()
            self._update_hint()

    def _default_summary(self):
        saved = self.defaults
        name, provider = saved["agent"], saved["scope"]["provider"]
        title = label("agent", name) if name else "不启用"
        if name in ("cli", "chat_api"):
            if (all(saved[key] == self.state[key] for key in ("agent", "model", "effort"))
                    and (name != "cli" or provider == self.state["scope"]["provider"])):
                self.summary.setText("模型设置与本机默认值相同。")
                self.summary.setToolTip("")
                return
            title = PROVIDERS.get(provider, provider) if name == "cli" else "对话 API"
            model = saved["model"] or ("默认模型" if name == "cli" else "未填模型 ID")
            level = dict(EFFORTS).get(saved["effort"], saved["effort"])
            self.summary.setToolTip(f"{title} · {model} · 思考等级 {level}")
            short = self.summary.fontMetrics().elidedText(model, Qt.TextElideMode.ElideMiddle, 175)
            title = f"{title} · {short} · 思考等级 {level}"
        else:
            self.summary.setToolTip(title)
            title = _shorten(title, 24)
        self.summary.setText("本机默认　" + title)

    def _render(self):
        for combo in (self.profile, self.model, self.provider, self.asr):
            if combo.view().isVisible():
                combo.hidePopup()
        live = self.current is not None
        state = self.state
        agent = state["agent"]
        configurable = agent in ("cli", "chat_api")
        self.engine_row.setVisible(not live)
        self.default_options.setVisible(not live)
        self.summary.setVisible(live)
        self.status.setVisible(live)
        self.reset.setVisible(live and bool(agent))
        self.profile.parentWidget().setVisible(live and len(state["profiles"]) > 1)
        self.provider.parentWidget().setVisible(agent == "cli")
        provider = state["scope"]["provider"]
        _fill_combo(self.provider, [(title, p) for p, title in PROVIDERS.items()
                                    if p != "custom" or provider == p or state.get("has_custom")], provider)
        self._render_model(state)
        self.model.parentWidget().setVisible(configurable)
        placeholder = "默认模型 · 输入 ID 后按回车" if agent == "cli" else "输入模型 ID 后按回车"
        self.model.lineEdit().setPlaceholderText(placeholder)
        self.model.setToolTip("选择模型，或输入模型 ID 后按回车")
        self.effort.widget.parentWidget().setVisible(configurable)
        self.effort.update(state["effort"])
        voice = live and state["voice"]
        self.asr.parentWidget().setVisible(voice and bool(state["asr_choices"]))
        self.voice_row.setVisible(live and self.current.realtime_voice)
        self.set_defaults_enabled(self.defaults_enabled)
        self._update_hint()
        if live:
            self._default_summary()
            self._render_session(state)

    def _update_hint(self):
        if not self.current and self.desktop.state:
            self.hint.setText("只改下次使用的设置。结束实时对话后可换引擎。")
        elif not self.current:
            self.hint.setText("用于桌面和新连接。频道已有的设置优先。")
        elif self.current is self.desktop and self.separate:
            self.hint.setText("已单独设置默认值。模型调整只影响当前桌面对话。")
        elif self.current is self.desktop:
            self.hint.setText("调整桌面实时对话，同时保存为本机默认值。")
        elif self.state["agent"] not in ("cli", "chat_api"):
            self.hint.setText("调整当前频道，不影响桌面对话。")
        elif self.current.shared:
            self.hint.setText("各频道共用后端和模型，按频道记住思考等级。")
        else:
            self.hint.setText("模型设置仅对所选频道生效，断开后不保留。")

    def _render_session(self, state):
        labels = state.get("profile_labels", {})
        _fill_combo(self.profile, [(labels.get(p) or ("默认频道" if p == "default" else p), p)
                                   for p in state["profiles"]], state["scope"]["profile"])
        choices = [(label("asr", name), name) for name in state["asr_choices"]]
        _fill_combo(self.asr, choices, state["asr_engine"])
        if self.current.realtime_voice:
            self.barge_label.setVisible(state["tts"])
            self.barge.setVisible(state["tts"])
            self.barge.setChecked(state["barge"])
            self.outdoor.setChecked(state["outdoor_enabled"])
        agent = state["agent"]
        summary = [label("agent", agent) if agent else "仅接收"]
        if state["voice"]:
            summary.append("识别已就绪" if state["listening"] else "识别未启用")
            if state["tts"]:
                summary.append("合成已就绪")
        self.status.setText("正在更新会话…" if self.current.waiting else " · ".join(summary))
