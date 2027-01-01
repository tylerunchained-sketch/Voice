"""Declarative configuration forms. Only settings and explicitly saved snippets go to QSettings."""
import json
from urllib.parse import quote

from PySide6.QtCore import QEvent, QPointF, QProcess, Qt
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractSpinBox, QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFileDialog, QFrame, QInputDialog, QLineEdit,
    QPlainTextEdit, QScrollArea, QSpinBox, QStyle, QStyleOptionButton, QVBoxLayout, QWidget,
)

from . import plugins
from .service import interpreter, isolate_access
from .widgets import COLORS, _Segmented, _button, _caption, _combo, _fill_combo, _label, _row


def read_json(settings, key, default):
    try:
        result = json.loads(settings.value(key, ""))
        if isinstance(result, type(default)):
            return result
    except (TypeError, ValueError):
        pass
    return default


def option_key(kind, name):
    return "options/" + kind + "/" + quote(name, safe="")


def specification(settings, kind, name):
    return {"name": name or "", "options": read_json(settings, option_key(kind, name or ""), {})}


CLI_FIELDS = ("executable", "args", "model", "models", "model_aliases", "effort")


def _cli_options(options):
    return {key: options[key] for key in CLI_FIELDS if isinstance(options.get(key), str)}


def _cli_profiles(saved):
    return {p: _cli_options(values) for p, values in saved.items()
            if p in ("codex", "agy", "claude", "custom") and isinstance(values, dict)}


def cli_presets(settings):
    """Remember provider-specific settings without ever switching the project directory."""
    profiles = _cli_profiles(read_json(settings, "cli/presets", {}))
    active = specification(settings, "agent", "cli")["options"]
    if active:
        profiles[active.get("provider") or "codex"] = _cli_options(active)
    return profiles


def saved_codex_window(profiles):
    """Only project a safe number from saved arguments for a channel switch."""
    from .agent_protocol import cli_arguments

    try:
        return cli_arguments("codex", profiles.get("codex", {}).get("args"))[1]
    except ValueError:
        pass  # An invalid inactive preset must not block use of other providers.


def retire_legacy_window(settings):
    key = option_key("extension", "companion")
    legacy = read_json(settings, key, {})
    if legacy.pop("daily_astra_544k", None) is True:
        settings.setValue(key, json.dumps(legacy, ensure_ascii=False))


def save_presets(settings, profiles):
    # Once the shared window is edited, removing it must restore the client
    # default, not resurrect the retired per-role setting. Keep undo atomic.
    if saved_codex_window(profiles) != saved_codex_window(cli_presets(settings)):
        retire_legacy_window(settings)
    settings.setValue("cli/presets", json.dumps(profiles, ensure_ascii=False))


def save_cli(settings, options, drafts=None):
    profiles = cli_presets(settings)
    if drafts:
        profiles.update(_cli_profiles(drafts))
    profiles[options.get("provider") or "codex"] = _cli_options(options)
    save_presets(settings, profiles)
    settings.setValue(option_key("agent", "cli"), json.dumps(options, ensure_ascii=False))


def _device_value(field):
    index = field.currentIndex()
    text = field.currentText().strip()
    return field.itemData(index) if index >= 0 and text == field.itemText(index) else text


def _device_items(field, items, saved):
    current = saved or ""
    field.clear()
    field.addItem("系统默认", "")
    selected = 0
    for label, value in items:
        field.addItem(label, value)
        if current == value:
            selected = field.count() - 1
    if current and not selected:
        label = (f'原设备 #{current.get("index", "?")} · {current.get("name", "")}'
                 if isinstance(current, dict) else str(current))
        field.addItem(label, current)
        selected = field.count() - 1
    field.setCurrentIndex(selected)
    field.setToolTip(field.currentText())


def _browse(owner, edit, directory):
    if directory:
        path = QFileDialog.getExistingDirectory(owner, "选择目录", edit.text())
    else:
        path = QFileDialog.getOpenFileName(owner, "选择文件", edit.text())[0]
    if path:
        edit.setText(path)


class _Check(QCheckBox):
    """Keep the native checkbox and add a visible check on the dark theme."""
    def paintEvent(self, event):
        super().paintEvent(event)
        if self.isChecked():
            option = QStyleOptionButton()
            self.initStyleOption(option)
            box = self.style().subElementRect(QStyle.SubElement.SE_CheckBoxIndicator, option, self)
            center = QPointF(box.center())
            with QPainter(self) as p:
                p.setRenderHint(QPainter.RenderHint.Antialiasing)
                p.setPen(QPen(QColor(COLORS["accent_ink"]), 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawPolyline([center + QPointF(-3.5, 0), center + QPointF(-.5, 3), center + QPointF(4.5, -3)])


class _CodexWindow(QWidget):
    """An editor for part of args. It never stores a second setting."""

    def __init__(self, legacy):
        super().__init__()
        self.legacy = legacy
        self.reset = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        title = "上下文长度（token）"
        layout.addWidget(_label(title, "rowTitle"))
        self.edit = QLineEdit()
        self.edit.setAccessibleName(title)
        self.edit.setPlaceholderText("留空使用 Codex 默认值")
        layout.addWidget(self.edit)
        self.note = _caption()
        layout.addWidget(self.note)

    def load(self, field):
        from .agent_protocol import argument_list, split_codex_window

        self.original = field.text()
        try:
            window, rest = split_codex_window(argument_list(self.original))
        except ValueError:
            window = None  # Leave invalid arguments visible for correction.
        else:
            if window:
                field.setText(json.dumps(rest, ensure_ascii=False))
        self.other = field.text()
        self.inherited = self.legacy and not self.reset and not window
        self.initial = "544000" if self.inherited else str(window or "")
        self.edit.setText(self.initial)
        self.note.setText("沿用旧版 Astra 设置，客户端已指定时优先。清空可取消，修改后所有 Codex 会话共用。"
                          if self.inherited else "日常、读书和其他 Codex 会话共用长度。长上下文可能增加用量和等待时间。")

    def finish_edit(self):
        if self.initial and not self.edit.text().strip():
            self.reset = True

    def merge(self, raw):
        from .agent_protocol import argument_list, split_codex_window

        text = self.edit.text().strip()
        if text == self.initial and raw == self.other:
            return self.original
        if text and (not text.isascii() or not text.isdecimal() or len(text) > 19 or not 0 < int(text) < 2**63):
            raise ValueError("上下文长度请填写正整数或留空。")
        pasted, args = split_codex_window(argument_list(raw))
        if pasted is not None:
            if (text != self.initial or text and not self.inherited) and str(pasted) != text:
                raise ValueError("上下文长度与附加参数冲突，请只在上下文长度栏填写。")
            return raw
        if not text or self.inherited and text == self.initial:
            return raw
        return json.dumps(["-c", f"model_context_window={int(text)}", *args], ensure_ascii=False)


class OptionsDialog(QDialog):
    def __init__(self, parent, kind, name, saved, *, schema=None, presets=None, legacy_window=False):
        super().__init__(parent)
        self.setWindowTitle(plugins.label(kind, name))
        self.resize(475, 610)
        self.sections = {}
        self.section_for = {}
        self.tabs = None
        self.kind, self.name, self.saved = kind, name, saved
        self.values = {}
        self.fields = {}
        self.presets = dict(presets or {})
        self.codex_window = None
        self._legacy_window = legacy_window
        self.devices = {}
        self.preview = False
        self.process = None
        self.scanner = None
        self.auto_fill = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        layout.addWidget(_label(self.windowTitle(), "title"))
        self.hint = _caption("正在读取可用选项…")
        layout.addWidget(self.hint)
        self.scroll = scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body = QWidget(objectName="page")
        self.form = QVBoxLayout(body)
        self.form.setContentsMargins(0, 0, 8, 0)
        self.form.setSpacing(8)
        scroll.setWidget(body)
        layout.addWidget(scroll, 1)
        if kind == "tts":
            self.sample = QLineEdit("你好，这是一段声音试听。欢迎使用 Voice。")
            self._samples = {"zh": self.sample.text(), "en": "Hello, this is a voice sample. Welcome to Voice."}
            self.sample.setAccessibleName("试听文字")
            self.sample.setPlaceholderText("请输入适合此声音的试听文字")
            self.sample.textChanged.connect(lambda s: self.test.setEnabled(bool(s.strip()) and self.save.isEnabled()))
            layout.addWidget(_label("试听文字", "rowTitle"))
            layout.addWidget(self.sample)
        self.save = _button("保存", self.accept, "primary")
        self.test = _button("试听并保存", self._preview)
        self.test.setVisible(kind == "tts")
        self.save.setEnabled(False)
        self.save.setDefault(True)
        self.test.setEnabled(False)
        _row(layout, _button("取消", self.reject, "ghost"), self.test, self.save, expand=self.save)
        if schema is None:
            self.process = QProcess(self)
            isolate_access(self.process)
            self.process.setReadChannel(QProcess.ProcessChannel.StandardOutput)
            self.process.finished.connect(self._loaded)
            self.process.errorOccurred.connect(lambda *_: self.hint.setText("请检查引擎是否已安装。"))
            self.process.start(interpreter(), ["-B", "-m", "voice.runtime", "--describe", kind, name])
        else:
            self.populate(schema)

    def eventFilter(self, obj, event):
        # A pass over a form while scrolling should not change a sampling value.
        if event.type() == QEvent.Type.Wheel and not obj.hasFocus():
            event.ignore()
            return True
        return super().eventFilter(obj, event)

    def accept(self):
        if self.scanner or not self.save.isEnabled():
            return
        from .configuration import validate, validate_group
        try:
            for key, spec in self.specs.items():
                if self.kind == "extension":
                    if self.values[key]() == self.initial_options[key]:
                        continue
                elif not (spec.get("absolute") or spec.get("format") or "allowed_lines" in spec):
                    continue
                value = validate(spec, self.values[key]())
                if spec.get("absolute"):
                    self.fields[key].setText(value)
            key = None
            validate_group(self.kind + "." + self.name, self.options())
            if self.codex_window and self._provider == "codex":
                self.codex_window.finish_edit()
        except ValueError as error:
            self.preview = False
            if key is not None:
                self.hint.setText(f"{self.specs[key]['label']} · {error}")
                self._section(self.section_for[key])
                self.fields[key].setFocus()
                self.scroll.ensureWidgetVisible(self.fields[key])
            else:
                self.hint.setText(str(error))
                if (self.kind, self.name) == ("tts", "breeze"):
                    from .breeze import missing_reference
                    missing = missing_reference(self.options())
                    if missing:
                        self._section(self.section_for[missing[0]])
                        self.fields[missing[0]].setFocus()
            return
        super().accept()

    def discover_devices(self):
        # PortAudio discovery can be slow. Choosing the default or entering a
        # custom query remains possible while the isolated probe is running.
        if not self.devices or self.process:
            return
        self.process = QProcess(self)
        isolate_access(self.process)
        self.process.finished.connect(self._device_list)
        self.process.errorOccurred.connect(lambda *_: self.hint.setText("设备列表暂不可用，可手动输入设备名。"))
        self.hint.setText("正在查找设备…")
        self.process.start(interpreter(), ["-B", "-m", "voice.runtime", "--describe", "devices", "list"])

    def _device_list(self, *_):
        try:
            choices = json.loads(bytes(self.process.readAllStandardOutput()))
            for key, field in self.devices.items():
                _device_items(field, choices[key], _device_value(field))
            self.hint.setText("可选择设备，也可输入名称。选「系统默认」跟随 Windows。")
        except (ValueError, TypeError, KeyError):
            self.hint.setText("设备列表暂不可用，可手动输入设备名。")

    def _loaded(self, *_):
        try:
            info = json.loads(bytes(self.process.readAllStandardOutput()))
            if "error" in info:
                self.hint.setText(info["error"])
                return
            self.populate(info["fields"])
        except (KeyError, TypeError, ValueError, OverflowError):
            self.hint.setText("无法读取配置项，请检查插件版本与运行环境。")

    def done(self, status):
        scanner, self.scanner = self.scanner, None
        if scanner and scanner.state() != QProcess.ProcessState.NotRunning:
            scanner.kill()
            scanner.waitForFinished(750)
        if self.process and self.process.state() != QProcess.ProcessState.NotRunning:
            self.process.kill()
            self.process.waitForFinished(750)
        super().done(status)

    def _preview(self):
        self.preview = True
        self.accept()

    def populate(self, fields):
        self.hint.setText("设置保存在本机。" if fields else "此引擎无需额外配置。")
        from .configuration import default

        self.specs = {}
        section = "基本"
        forms = {}
        reference_forms = {}
        for spec in fields:
            key = spec["key"]
            if isinstance(spec.get("section"), str) and spec["section"].strip():
                section = spec["section"].strip()
            self.section_for[key] = section
            if section not in forms:
                page = self.sections[section] = QWidget(objectName="page")
                form = forms[section] = QVBoxLayout(page)
                form.setContentsMargins(0, 0, 0, 0)
                form.setSpacing(8)
                self.form.addWidget(page)
            form = reference_forms.get(key, forms[section])
            self.specs[key] = {"type": "string", **spec, "default": default(spec)}
            kind = spec.get("type", "string")
            label = spec.get("label", key)
            value = self.saved.get(key, spec.get("default"))
            if (self.kind, self.name, key) == ("agent", "cli", "args"):
                self.codex_window = _CodexWindow(self._legacy_window)
                form.addWidget(self.codex_window)
            if kind != "bool":
                form.addWidget(_label(label, "rowTitle"))
            if (self.kind, self.name, key) == ("tts", "breeze", "ref_language"):
                from .breeze import REFERENCES
                self.reference_switch = _Segmented([(code, label) for label, code in spec["choices"]],
                                                   self._select_reference)
                field = self.reference_switch.widget
                read = lambda: self._reference_language
                self._reference_pages = {}
                for language, keys in REFERENCES.items():
                    page = self._reference_pages[language] = QWidget(objectName="page")
                    pair = QVBoxLayout(page)
                    pair.setContentsMargins(0, 0, 0, 0)
                    pair.setSpacing(8)
                    for k in keys:
                        reference_forms[k] = pair
            elif kind == "bool":
                field = _Check(label)
                field.setChecked(bool(value))
                read = field.isChecked
            elif kind in ("int", "float"):
                field = QSpinBox() if kind == "int" else QDoubleSpinBox()
                field.setMinimumHeight(30)
                if kind == "float":
                    field.setDecimals(spec.get("decimals", 3))
                    field.setSingleStep(spec.get("step", 0.05))
                field.setRange(spec.get("min", -999999), spec.get("max", 999999))
                field.setValue(value if value is not None else 0)
                read = field.value
            elif kind == "text":
                field = QPlainTextEdit()
                field.setPlainText(value or "")
                field.setMaximumHeight(88)
                read = field.toPlainText
            elif kind == "device":
                field = _combo(lambda _: None)
                field.setEditable(True)
                field.setInsertPolicy(field.InsertPolicy.NoInsert)
                field.lineEdit().setPlaceholderText("系统默认")
                field.lineEdit().setClearButtonEnabled(True)
                field.currentTextChanged.connect(field.setToolTip)
                self.devices[key] = field
                _device_items(field, [], value)
                read = lambda combo=field: _device_value(combo)
            elif kind == "choice":
                field = _combo(lambda _: None)
                options = [(text, data) for text, data in spec["choices"]]
                if value is None and options:
                    value = options[0][1]
                if all(data != value for _, data in options):
                    options.append(("不可用 · " + str(value), value))
                _fill_combo(field, options, value)
                field.currentTextChanged.connect(field.setToolTip)
                read = field.currentData
            else:
                field = QLineEdit(str(value or ""))
                field.setPlaceholderText(spec.get("placeholder", ""))
                read = field.text
            if isinstance(field, QAbstractSpinBox):
                field.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
                field.installEventFilter(self)
            field.setAccessibleName(label)
            self.values[key] = read
            self.fields[key] = field
            if kind in ("file", "directory"):
                browse = _button("浏览…", lambda _=False, f=field, d=kind == "directory": _browse(self, f, d))
                _row(form, field, browse, expand=field)
            else:
                form.addWidget(field)
            if key == "ref_language" and hasattr(self, "reference_switch"):
                for page in self._reference_pages.values():
                    form.addWidget(page)
                form.addWidget(_caption("两套音频和逐字稿分别保存。选中哪一套，保存后就用哪一套。"))
                self._select_reference(value)
            if spec.get("hint") and not (key == "args" and self.codex_window):
                form.addWidget(_caption(spec["hint"]))
            form.addSpacing(4)
        self.form.addStretch()
        if "model" in self.section_for and (self.kind, self.name) in (
                ("asr", "omni_30b"), ("asr", "qwen3_asr"), ("tts", "breeze"), ("tts", "vits"), ("asr", "transducer")):
            self.auto_fill = _button("从模型目录自动填写…", self._choose_folder)
            forms[self.section_for["model"]].insertWidget(0, self.auto_fill)
        if len(forms) > 1:
            choices = [(title, title) for title in forms]
            if len(forms) <= 6 and sum(map(len, forms)) <= 21:
                self.tabs = _Segmented(choices, self._section)
                nav = self.tabs.widget
            else:
                self.tabs = nav = _combo(self._section)
                _fill_combo(nav, choices, next(iter(forms)))
            nav.setAccessibleName("配置分类")
            self.layout().insertWidget(self.layout().indexOf(self.scroll), nav)
            self._section(next(iter(forms)))
        if self.kind == "agent" and self.name == "cli" and "provider" in self.fields:
            self._provider = self.values["provider"]() or "codex"
            self.fields["provider"].activated.connect(self._switch_provider)
            self._show_codex_window()
            self.hint.setText("各后端分别保存程序、模型和参数，工作目录共用。")
        if self.kind == "extension" or "idle_minutes" in self.fields:
            # Compare with the populated controls so defaults and values
            # normalized by Qt aren't mistaken for edits to sparse profiles.
            self.initial_options = self.options()
        self._scan_state(False)

    def _select_reference(self, language):
        previous = getattr(self, "_reference_language", "zh")
        self._samples[previous] = self.sample.text()
        self._reference_language = language
        self.reference_switch.update(language)
        for code, page in self._reference_pages.items():
            page.setVisible(code == language)
        self.sample.setText(self._samples[language])

    def _section(self, selected):
        if not self.tabs or selected not in self.sections:
            return
        if isinstance(self.tabs, _Segmented):
            self.tabs.update(selected)
        else:
            self.tabs.setCurrentIndex(self.tabs.findData(selected))
        for key, page in self.sections.items():
            page.setVisible(key == selected)
        self.scroll.verticalScrollBar().setValue(0)

    def _scan_state(self, busy):
        if self.auto_fill:
            self.auto_fill.setEnabled(not busy)
            self.form.parentWidget().setEnabled(not busy)
        self.save.setEnabled(not busy)
        self.test.setEnabled(not busy and self.kind == "tts" and bool(self.sample.text().strip()))

    def _choose_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "选择安装目录或解压后的模型目录")
        if not folder or self.scanner:
            return
        process = self.scanner = QProcess(self)
        isolate_access(process)
        self._scan_state(True)
        self.hint.setText("正在查找程序和模型文件…")
        process.finished.connect(lambda *_: self._scanned(process))
        process.errorOccurred.connect(lambda *_: self._scanned(process))
        process.start(interpreter(), ["-B", "-m", "voice.settings_cli", "detect", folder])

    def _scanned(self, process):
        if self.scanner is not process:
            return
        self.scanner = None
        self._scan_state(False)
        try:
            data = json.loads(bytes(process.readAllStandardOutput()))
            if not data.get("ok"):
                self.hint.setText(data.get("error") or "未找到模型文件。")
                return
            self._fill_layout(data["candidates"])
        except (ValueError, KeyError, TypeError):
            self.hint.setText("未完成自动填写，可以重新选择模型目录或手动填写。")
        finally:
            process.deleteLater()

    def _pick_item(self, title, choices):
        if len(choices) == 1:
            return choices[0]
        selected, ok = QInputDialog.getItem(self, "选择模型文件", title, choices, 0, False)
        if ok:
            return selected
        self.hint.setText("已取消选择，原设置未变。")
        return None

    def _fill_layout(self, candidates):
        from .model_discovery import model_options
        group = self.kind + "." + self.name
        matches = [c for c in candidates if c["group"] == group]
        if not matches:
            self.hint.setText("没有找到这个引擎的模型。请选择解压后的目录，或在下方手动填写。")
            return
        labels = [f"{c['directory']}  {c['options'].get('backend', '')}".rstrip() for c in matches]
        choice = self._pick_item("请选择模型目录", labels)
        if not choice:
            return
        selected = matches[labels.index(choice)]
        result = dict(selected["options"])
        for key, paths in selected["choices"].items():
            value = self._pick_item(self.specs[key]["label"], paths)
            if not value:
                return
            result[key] = value
        updates = model_options(group, result, self.options(), self.specs)
        for key, value in updates.items():
            field = self.fields[key]
            if isinstance(field, QComboBox):
                field.setCurrentIndex(field.findData(value))
            elif isinstance(field, QCheckBox):
                field.setChecked(value)
            elif isinstance(field, QPlainTextEdit):
                field.setPlainText(value)
            elif isinstance(field, (QSpinBox, QDoubleSpinBox)):
                field.setValue(value)
            else:
                field.setText(value)
        missing = list(selected["missing"])
        if group == "tts.breeze":
            from .breeze import missing_reference
            missing.extend(missing_reference(self.options()))
        if missing:
            self._section(self.section_for.get(missing[0]))
        else:
            self._section(self.section_for.get("model"))
        labels = [self.specs.get(k, {}).get("label", k) for k in missing]
        self.hint.setText(("请核对或补充 " + "、".join(labels) + "。") if labels else
                          "已填入模型文件。核对后点保存即可生效。")

    def _show_codex_window(self):
        if self.codex_window:
            self.codex_window.setVisible(self._provider == "codex")
            if self._provider == "codex":
                self.codex_window.load(self.fields["args"])

    def _switch_provider(self, index):
        provider = self.fields["provider"].itemData(index)
        if provider == self._provider:
            return
        # Looking at an unconfigured backend is not an instruction to add it.
        # Keep explicit edits, including clearing a previously saved value.
        try:
            draft = _cli_options(self.options())
            if self.codex_window and self._provider == "codex":
                from .configuration import validate_group
                validate_group("cli.codex", draft)
                self.codex_window.finish_edit()
        except ValueError as error:
            self.fields["provider"].setCurrentIndex(self.fields["provider"].findData(self._provider))
            self.hint.setText(str(error))
            return
        if self._provider in self.presets or any(value != ("[]" if key == "args" else "")
                                                 for key, value in draft.items()):
            self.presets[self._provider] = draft
        self._provider = provider
        saved = self.presets.get(provider, {})
        for key in CLI_FIELDS:
            field = self.fields.get(key)
            if field is None:
                continue
            value = saved.get(key, "[]" if key == "args" else "")
            if key == "effort":
                field.setCurrentIndex(max(0, field.findData(value)))
            elif isinstance(field, QPlainTextEdit):
                field.setPlainText(value)
            else:
                field.setText(value)

        self._show_codex_window()

    def options(self):
        options = {key: read() for key, read in self.values.items()}
        if self.codex_window and self._provider == "codex":
            options["args"] = self.codex_window.merge(options["args"])
        return options
