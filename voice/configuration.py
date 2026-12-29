"""Public configuration vocabulary shared by the panel and the local controller."""
import hashlib
import json
import math
from pathlib import Path

from PySide6.QtCore import QSettings

from . import dictation_text, plugins
from .environment import data_root, managed_root, profile_name
from .preferences import CLI_FIELDS, cli_presets, option_key, read_json, save_cli, save_presets, specification


PROVIDERS = ("codex", "agy", "claude", "custom")
SWITCHES = {
    "topmost": ("置顶", False), "muted": ("静音", False), "direct": ("T3 直聊", False),
    "hotkey": ("右 Alt 听写", True), "hold": ("按住说话", False),
    "global_stop": ("全局停止", True), "commands": ("语音指令", True),
    "barge": ("插话打断", True), "narrate": ("过程播报", True),
    "preload_asr": ("启动时加载语音识别", False), "preload_tts": ("启动时加载语音合成", False),
    "auto_connect_discord": ("启动时自动连接 Discord", False),
}
BASIC = ("desktop", "engines", "audio", "dictation", "t3", "reading")


def user_settings():
    name = profile_name()
    root = data_root() if name else managed_root()
    return settings_for(name, root)


def settings_for(name, root):
    """Resolve the same INI for the running desktop and an offline upgrade."""
    if root is not None:
        filename = f"Voice-{name}.ini" if name else "Voice.ini"
        settings = QSettings(str(root / "Profiles" / filename), QSettings.Format.IniFormat)
    else:
        settings = QSettings(QSettings.Format.IniFormat, QSettings.Scope.UserScope, "VoiceFramework", "Voice")
    settings.setFallbacksEnabled(False)
    return settings


def audio_fields():
    return [
        dict(key="input", type="device", label="麦克风 · 输入设备"),
        dict(key="output", type="device", label="扬声器 · 输出设备"),
        dict(key="aliases", label="助手称呼及别名，逗号分隔"),
        dict(key="vad", type="file", label="Silero VAD 模型（可选）"),
        dict(key="partial_asr", type="directory", label="Paraformer 辅助断句目录（可选）"),
        dict(key="threshold", type="float", label="无 VAD 模型时的声音阈值",
             min=0.001, max=1, step=0.002, decimals=3, default=0.018),
        dict(key="outdoor", type="bool", label="户外模式"),
        dict(key="outdoor_window", type="float", label="户外模式热窗口（秒）", min=20, max=30, default=25),
    ]


def dictation_fields():
    return [
        dict(key="paste", type="bool", label="用 Ctrl+V 粘贴听写文字",
             hint="默认直接输入。开启后临时使用剪贴板，粘贴完恢复原文字。遇到文件或富文本时改用直接输入。"),
        dict(key="paste_apps", type="text", label="单独使用粘贴的应用（每行一个进程名）",
             hint="适用于不支持直接输入的编辑器，例如 Editor.exe。T3 主对话直聊仍走直接发送。"),
        *dictation_text.fields(),
    ]


def groups():
    return [*BASIC, *("cli." + p for p in PROVIDERS),
            *("channel_access." + n for n in plugins.names("channel") if n != "discord"),
            *(kind + "." + name for kind in plugins.KINDS for name in plugins.names(kind))]


def fields(group, describe=plugins.describe):
    if group == "desktop":
        return [
            dict(key="volume", type="int", label="音量（%）", min=0, max=150, default=100),
            dict(key="speed", type="float", label="语速（倍）", min=0.8, max=1.6, step=0.01, decimals=2, default=1.0),
            *(dict(key=k, type="bool", label=title, default=d) for k, (title, d) in SWITCHES.items()),
        ]
    if group == "engines":
        return [dict(key=kind, type="choice", label=title, default="",
                     choices=[("不启用", "")] + [(plugins.label(kind, n), n) for n in plugins.names(kind)])
                for kind, title in (("asr", "语音识别"), ("tts", "语音合成"), ("agent", "对话引擎"), ("channel", "渠道"))]
    if group == "audio":
        return audio_fields()
    if group == "dictation":
        return dictation_fields()
    if group == "t3":
        return [dict(key="launcher", type="file", label="T3 CLI 路径（留空自动定位）"),
                dict(key="reply_mode", type="choice", label="T3 回复自动朗读", default="manual",
                     choices=[("手动选项目", "manual"), ("自动跟随全部项目", "auto")]),
                dict(key="projects", type="projects", label="手动模式的项目路径与朗读开关", default={})]
    if group == "reading":
        return [dict(key="snippets", type="snippets", label="常用文本列表，每项含 label 和 text", default=[])]
    kind, _, name = group.partition(".")
    if kind == "channel_access" and name != "discord" and name in plugins.names("channel"):
        return [
            dict(key="auto_connect", type="bool", label="启动时自动连接所选渠道"),
            dict(key="extensions", type="bool", label="允许已启用的扩展使用此渠道的当前配置"),
        ]
    if kind == "cli" and name in PROVIDERS:
        from .agents import CommandAgent
        return [f for f in CommandAgent.fields() if f["key"] in CLI_FIELDS]
    if kind in plugins.KINDS and name in plugins.names(kind):
        return describe(kind, name)
    raise ValueError(f"找不到设置组 {group}，使用 list 查看所有设置组。")


def default(field):
    if "default" in field:
        return field["default"]
    kind = field.get("type")
    if kind == "choice" and field.get("choices"):
        return field["choices"][0][1]
    if kind in ("int", "float"):
        return max(field.get("min", -999999), min(0, field.get("max", 999999)))
    return False if kind == "bool" else ""


def schema(group, describe=plugins.describe):
    result = {}
    for f in fields(group, describe):
        key = f["key"]
        if not isinstance(key, str) or not key or key in result:
            raise ValueError("引擎的配置项名称重复或为空。")
        result[key] = {"type": "string", **f, "default": default(f)}
    return result


def _channel_binding(settings, name):
    # Bind approval to the exact destination without duplicating potentially sensitive plugin options.
    spec = specification(settings, "channel", name)
    return hashlib.sha256(json.dumps(spec, sort_keys=True).encode("utf-8")).hexdigest()


def values(settings, group):
    if group == "desktop":
        return dict(volume=settings.value("volume", 100, type=int),
                    speed=settings.value("speed", 100, type=int) / 100,
                    **{k: settings.value(k, d, type=bool) for k, (_, d) in SWITCHES.items()})
    if group == "engines":
        return {k: settings.value(k, "", type=str) for k in plugins.BUILTINS}
    if group in ("audio", "dictation"):
        return read_json(settings, group, {})
    if group == "t3":
        return dict(launcher=settings.value("t3/launcher", "", type=str),
                    reply_mode="auto" if settings.value("t3/reply_mode") == "auto" else "manual",
                    projects=read_json(settings, "t3/projects", {}))
    if group == "reading":
        return dict(snippets=read_json(settings, "snippets", []))
    kind, _, name = group.partition(".")
    if kind == "channel_access":
        access = read_json(settings, option_key(kind, name), {})
        return dict(auto_connect=access.get("auto_connect") is True,
                    extensions=access.get("extensions") == _channel_binding(settings, name))
    if kind == "cli":
        return cli_presets(settings).get(name, {})
    return specification(settings, kind, name)["options"]


def topic_items(text):
    try:
        rows = json.loads(text)
        if not isinstance(rows, list):
            raise ValueError
        for row in rows:
            if (not isinstance(row, dict) or row.keys() != {"terms", "text"}
                    or not isinstance(row["text"], str) or not row["text"].strip()
                    or not isinstance(row["terms"], list)
                    or not all(isinstance(t, str) and t.strip() for t in row["terms"])):
                raise ValueError
    except ValueError:
        raise ValueError("请核对背景资料。每一项都需要 terms 关键词列表和 text 正文。") from None
    return rows


def validate(field, value):
    if value is None:
        return field["default"]
    kind = field["type"]
    if kind == "bool":
        valid = type(value) is bool
    elif kind in ("float", "int"):
        valid = (type(value) is int or kind == "float" and type(value) is float)
        if valid:
            lo, hi = field.get("min", -999999), field.get("max", 999999)
            if not lo <= value <= hi or not math.isfinite(value):
                raise ValueError(f"取值范围为 {lo} 到 {hi}")
            if kind == "float" and round(value, field.get("decimals", 3)) != value:
                raise ValueError(f"最多支持 {field.get('decimals', 3)} 位小数")
    elif kind == "choice":
        valid = any(type(value) is type(v) and value == v for _, v in field["choices"])
    elif kind == "projects":
        valid = isinstance(value, dict) and all(isinstance(k, str) and k.strip() and type(v) is bool
                                                for k, v in value.items())
    elif kind == "snippets":
        valid = isinstance(value, list) and all(
            isinstance(row, dict) and row.keys() == {"label", "text"}
            and all(isinstance(v, str) and v.strip() for v in row.values()) for row in value
        )
    elif kind == "device" and isinstance(value, dict):
        valid = (value.keys() == {"name", "index"} and type(value.get("index")) is int
                 and value["index"] >= 0 and isinstance(value.get("name"), str) and value["name"].strip())
    else:
        valid = isinstance(value, str) and "\x00" not in value
    if not valid:
        raise ValueError(f"需要 {kind} 类型的有效值，请用 schema 查看选项")
    if isinstance(value, str) and value.strip():
        if field.get("format") == "topics":
            topic_items(value)
        if field.get("format") == "timezone":
            from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
            try:
                ZoneInfo(value.strip())
            except (ValueError, ZoneInfoNotFoundError):
                raise ValueError("请填写有效时区，例如 Europe/London。") from None
        if "allowed_lines" in field and any(line.strip() and line.strip() not in field["allowed_lines"]
                                            for line in value.splitlines()):
            raise ValueError("每行请填写以下名称之一 " + "、".join(field["allowed_lines"]))
    if kind in ("file", "directory") and field.get("absolute"):
        value = value.strip()
        if value and not Path(value).is_absolute():
            if kind == "directory":
                raise ValueError("需要完整目录路径。")
            raise ValueError("需要完整文件路径，请勿粘贴令牌或文件内容")
    return value


class Draft:
    """Stage changes in memory. Saving one invalid value cannot leave half a patch on disk."""
    def __init__(self, settings):
        self.settings = settings
        self.pending = {}

    def value(self, key, fallback=None, **kwargs):
        if key in self.pending:
            return self.pending[key]
        return self.settings.value(key, fallback, **kwargs)

    def setValue(self, key, value):
        self.pending[key] = value

    def save(self, key, value):
        self.setValue(key, json.dumps(value, ensure_ascii=False))


def validate_group(group, options):
    """Check relationships between fields, also after selective undo."""
    if group == "tts.breeze":
        port, ws = options.get("port", 28088), options.get("ws_port", 0)
        if port == ws or (not ws and port == 65535):
            raise ValueError("Breeze 的 HTTP 与 WebSocket 端口不能相同或超出范围")
        if "ref_language" in options:
            from .breeze import REFERENCES, missing_reference
            language = options["ref_language"]
            # Keep an empty model-only setup possible. Switching presets
            # requires a complete pair and never borrows from the other one.
            configured = language != "zh" or any(options.get(k) for keys in REFERENCES.values() for k in keys)
            if configured and missing_reference(options):
                label = "英文" if language == "en" else "中文"
                raise ValueError(f"请补齐{label}参考音频和对应的逐字稿。")
    elif group == "asr.qwen3_asr" and options.get("relisten"):
        from .asr_terms import validate_words
        validate_words(options.get("relisten_words", ""))
    elif group == "dictation":
        dictation_text.validate(options)
    elif group == "channel.qq":
        from .channel_api import channel_profiles
        # The options dialog stages the owner separately until the user confirms.
        channel_profiles(dict(options, channel="c2c"))
    elif group == "channel.discord" and options.get("mode") != "voice":
        from .discord_settings import PanelSettings, pairs
        from .models import ProfileConfig

        name = options.get("default_profile", "").strip() or "default"
        profiles = {name: ProfileConfig(name, options.get("channel", "").strip())}
        for other, channel in pairs(options.get("profiles", ""), "文字频道").items():
            if other in profiles or any(p.discord_channel_id == channel for p in profiles.values()):
                raise ValueError("频道名称和 ID 不能重复")
            profiles[other] = ProfileConfig(other, channel)
        PanelSettings(profiles, options)
    elif (group == "agent.cli" or group.startswith("cli.")) and "args" in options:
        from .agent_protocol import cli_arguments
        provider = (options.get("provider") or "codex") if group == "agent.cli" else group.partition(".")[2]
        cli_arguments(provider, options["args"])


def _merge(draft, group, edits):
    current = values(draft, group)
    if group in ("desktop", "engines"):
        if edits.get("direct") and "hotkey" not in edits:
            edits = dict(edits, hotkey=True)
        for key, value in edits.items():
            draft.setValue(key, round(value * 100) if key == "speed" else value)
    elif group in ("t3", "reading"):
        for key, value in edits.items():
            if key in ("launcher", "reply_mode"):
                draft.setValue("t3/" + key, value)
            else:
                draft.save("t3/projects" if key == "projects" else "snippets", value)
    elif group in ("audio", "dictation"):
        current.update(edits)
        validate_group(group, current)
        draft.save(group, current)
    else:
        kind, _, name = group.partition(".")
        if kind == "channel_access":
            # Keep a previously granted binding intact when only auto-connect changes.
            key = option_key(kind, name)
            access = read_json(draft, key, {})
            access.update(edits)
            if edits.get("extensions"):
                access["extensions"] = _channel_binding(draft, name)
            draft.save(key, access)
        elif group == "agent.cli":
            provider = edits.get("provider", current.get("provider", "codex"))
            if provider != (current.get("provider") or "codex"):
                current = dict(cli_presets(draft).get(provider, {}), cwd=current.get("cwd", ""))
            current.update(edits)
            save_cli(draft, current)
        elif kind == "cli":
            current.update(edits)
            active = values(draft, "agent.cli")
            if (active.get("provider") or "codex") == name:
                active.update(edits)
                save_cli(draft, active)
            else:
                profiles = cli_presets(draft)
                profiles[name] = current
                save_presets(draft, profiles)
        else:
            current.update(edits)
            draft.save(option_key(kind, name), current)
        validate_group(group, current)
        if "args" in edits and (group == "cli.codex" or group == "agent.cli"
                                 and (current.get("provider") or "codex") == "codex"):
            if not json.loads(edits["args"] or "[]"):
                from .preferences import retire_legacy_window
                retire_legacy_window(draft)


def plan(settings, patch, describe=plugins.describe):
    if not isinstance(patch, dict) or not patch:
        raise ValueError("请提供按设置组组织的 JSON 对象。")
    draft = Draft(settings)
    # First prepare the per-backend choices, then select the active provider.
    for group in sorted(patch, key=lambda g: (g == "agent.cli", g)):
        changes = patch[group]
        if not isinstance(changes, dict) or not changes:
            raise ValueError(f"{group} 需要至少一个设置项。")
        specs = schema(group, describe)
        cleaned = {}
        for key, value in changes.items():
            if key not in specs:
                raise ValueError(f"没有 {group}.{key} 这个设置项。")
            try:
                cleaned[key] = validate(specs[key], value)
            except ValueError as error:
                raise ValueError(f"{group}.{key} 的{error}") from error
        _merge(draft, group, cleaned)
    return draft.pending
