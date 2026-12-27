"""Local names and channel preferences for Discord's native Voice panel."""
from dataclasses import replace
import re

PROVIDERS = ("codex", "agy", "claude")
EFFORTS = ("low", "medium", "high", "xhigh")
_RESERVED = {"panel", "status", "channel", "provider", "effort", "model", "new", "reset", "stop",
             "asr", "join", "leave", "bargein", "outdoor", "preset"}


def fields():
    return [
        dict(key="default_profile", section="频道", label="默认频道名称", default="default"),
        dict(key="profiles", label="其他文字频道（每行 名称=频道 ID）", type="text"),
        dict(key="labels", label="显示名称（每行 频道名称=标签）", type="text",
             hint="可在语音指令中使用标签，例如 work=工作。"),
        dict(key="commands", label="频道快捷指令（每行 指令=频道名称）", type="text",
             hint="例如 team=work，向机器人发送 !team 即可切换。"),
        dict(key="use_presets", section="模型与面板", type="bool", label="频道切换后端时沿用本机命令行配置",
             hint="仅使用内置后端的程序路径和模型选项。自定义后端及附加启动参数不参与切换。"),
        dict(key="shared_models", type="bool", label="所有频道共用模型和后端，并记住面板选择",
             hint="模型、后端同步，思考等级按频道分别记住。只修改 Discord，不改变桌面聊天。"),
        dict(key="panel_provider", label="共享后端（留空跟随桌面）", type="choice", default="",
             choices=[("跟随桌面", ""), ("Codex", "codex"), ("Antigravity", "agy"), ("Claude Code", "claude")]),
        dict(key="panel_models", label="共享模型（每行 后端=模型 ID）", type="text",
             hint="例如 codex=模型名称。留空时使用对应后端的配置。chat_api 表示对话 API。custom 仅调整已选自定义程序的模型。"),
        dict(key="profile_efforts", type="text", label="各频道思考等级",
             hint="每行 频道名称=等级 或 频道名称.后端=等级，例如 work.codex=high。后端专属设置优先。"),
        dict(key="presets", type="text", label="面板快捷档位",
             hint="每行 指令=后端,模型,思考等级,按钮名，按钮名可省略。例如 fast=codex,,low,快速。"
                  "前三项在面板上直接显示，也可发送 !fast。"),
    ]


def pairs(raw, title):
    result = {}
    for line in raw.splitlines():
        if not line.strip():
            continue
        name, _, value = line.partition("=")
        name, value = name.strip(), value.strip()
        if not name or not value or name in result:
            raise ValueError(f"{title}需要每行填写一对不重复的名称和值，用等号分隔。")
        result[name] = value
    return result


def _command(alias, taken):
    key = alias.lstrip("!！").casefold()
    if not key or re.search(r"\s", key) or key in _RESERVED or key in taken:
        raise ValueError("频道指令和档位名称不能空白、重复或与内置命令相同。")
    return key


class PanelSettings:
    def __init__(self, profiles, options):
        self.aliases = {}
        self.efforts = {}
        self.presets = {}
        self.titles = {}
        self.use_presets = options.get("use_presets") is True
        self.shared = options.get("shared_models") is True
        self.provider = options.get("panel_provider", "") if self.shared else ""
        self.models = pairs(options.get("panel_models", ""), "共享模型") if self.shared else {}
        if (self.provider and self.provider not in PROVIDERS
                or any(p not in (*PROVIDERS, "chat_api", "custom") for p in self.models)):
            raise ValueError("请检查共享后端和对应模型。")
        for key, label in pairs(options.get("labels", ""), "频道显示名称").items():
            if key not in profiles:
                raise ValueError("显示名称引用了未配置的频道。")
            profiles[key] = replace(profiles[key], label=label)
        for alias, name in pairs(options.get("commands", ""), "频道指令").items():
            command = _command(alias, self.aliases)
            if name not in profiles or any(p.casefold() == command and p != name for p in profiles):
                raise ValueError("频道指令的目标不存在或与其他频道同名。")
            self.aliases[command] = name
            profiles[name] = replace(profiles[name], command="!" + command)
        for target, effort in pairs(options.get("profile_efforts", ""), "频道思考等级").items():
            if target in profiles:
                name, provider = target, ""
            else:
                name, _, provider = target.rpartition(".")
                if provider not in (*PROVIDERS, "custom", "chat_api"):
                    raise ValueError("请检查思考等级对应的频道与后端。")
            if name not in profiles or effort not in EFFORTS:
                raise ValueError("请核对频道名称和思考等级，可选择 low、medium、high 或 xhigh。")
            self.efforts[name, provider] = effort
        for alias, text in pairs(options.get("presets", ""), "面板快捷档位").items():
            key = _command(alias, self.aliases.keys() | self.presets.keys() | {p.casefold() for p in profiles})
            parts = [s.strip() for s in text.split(",", 3)]
            if len(parts) < 3 or parts[0] not in PROVIDERS or parts[2] not in EFFORTS:
                raise ValueError("档位需要填写内置后端、模型和思考等级。请用英文逗号分隔。")
            provider, model, effort = parts[:3]
            self.presets[key] = dict(provider=provider, model=model, effort=effort)
            title = parts[3] if len(parts) == 4 else ""
            self.titles[key] = title or f"{alias} · {effort}"

    def scoped(self, name, provider, settings):
        options = dict(settings)
        effort = self.efforts.get((name, provider or "chat_api"), self.efforts.get((name, "")))
        if effort:
            options["effort"] = effort
        if (provider or "chat_api") in self.models:
            model = self.models[provider or "chat_api"]
            options["model"] = "" if model == "默认" else model
        return options

    def remember(self, profile, provider, patch):
        """Return just the three public choices. Never mirror any launch arguments or accounts."""
        saved = {}
        if "provider" in patch and provider in PROVIDERS:
            saved["panel_provider"] = self.provider = provider
        if "model" in patch:
            self.models[provider or "chat_api"] = patch["model"] or "默认"
            saved["panel_models"] = "\n".join(f"{key}={value}" for key, value in self.models.items())
        if "effort" in patch:
            provider = provider or "chat_api"
            if patch["effort"]:
                self.efforts[profile, provider] = patch["effort"]
            else:
                self.efforts.pop((profile, provider), None)
            saved["profile_efforts"] = "\n".join(
                f"{name}{'.' + backend if backend else ''}={effort}"
                for (name, backend), effort in self.efforts.items())
        return saved

    def shortcut(self, command, arg):
        if command == "preset":
            return self.presets.get(arg.casefold())
        if command not in self.presets and not arg:
            return None
        key = command + ("-" + arg.casefold() if arg else "")
        return self.presets.get(key)


def provider_name(name):
    key = re.sub(r"[-_\s]", "", name.casefold())
    return {"antigravity": "agy", "claudecode": "claude", "claudeagent": "claude"}.get(key, key)


def asr_alias_resolution(choices, aliases=None):
    """Return (unique_pairs, ambiguous_phrases) shared by Discord !asr and spoken commands."""
    normalized_owners: dict[str, set[str]] = {}
    raw_pairs: list[tuple[str, str]] = []
    for candidate in choices:
        key = re.sub(r"[-_\s]", "", candidate.casefold())
        if key:
            normalized_owners.setdefault(key, set()).add(candidate)
            raw_pairs.append((candidate, candidate))
        for alias in (aliases or {}).get(candidate, ()):
            clean = alias.strip()
            alias_key = re.sub(r"[-_\s]", "", clean.casefold())
            if clean and alias_key:
                normalized_owners.setdefault(alias_key, set()).add(candidate)
                raw_pairs.append((clean, candidate))
    seen: set[tuple[str, str]] = set()
    unique: list[tuple[str, str]] = []
    ambiguous: list[str] = []
    seen_ambiguous: set[str] = set()
    for phrase, candidate in raw_pairs:
        key = re.sub(r"[-_\s]", "", phrase.casefold())
        if len(normalized_owners.get(key, ())) != 1:
            if key not in seen_ambiguous:
                seen_ambiguous.add(key)
                ambiguous.append(phrase)
            continue
        item = (phrase.casefold(), candidate)
        if item not in seen:
            seen.add(item)
            unique.append((phrase, candidate))
    return unique, tuple(ambiguous)


def unique_asr_aliases(choices, aliases=None):
    """Return unambiguous (alias_text, canonical_engine) pairs shared by Discord !asr and spoken commands."""
    unique, _ = asr_alias_resolution(choices, aliases)
    return unique


def asr_command_targets(choices, aliases=None):
    """Build voice_protocol targets including explicit tombstones for ambiguous ASR aliases."""
    unique, ambiguous = asr_alias_resolution(choices, aliases)
    return [
        *((phrase, {"asr_engine": name}) for phrase, name in unique),
        *((phrase, {"asr_engine": None}) for phrase in ambiguous),
    ]


def asr_name(name, choices, *, aliases=None):
    if name in choices:
        return name
    key = re.sub(r"[-_\s]", "", name.casefold())
    resolved = {
        re.sub(r"[-_\s]", "", phrase.casefold()): candidate
        for phrase, candidate in unique_asr_aliases(choices, aliases)
    }
    if key in resolved:
        return resolved[key]
    # Check whether this key was explicitly ambiguous across choices before legacy shortcuts.
    all_keys = {
        re.sub(r"[-_\s]", "", alias.strip().casefold())
        for candidate in choices
        for alias in (candidate, *((aliases or {}).get(candidate, ())))
        if alias and alias.strip()
    }
    if key in all_keys:
        return name
    if key in ("omni", "omni30b"):
        return "omni_30b"
    if key in ("qwen", "qwen3", "qwenasr", "qwen3asr"):
        return "qwen3_asr"
    if key in ("cw", "capswriter"):
        return "capswriter" if "capswriter" in choices else "qwen3_asr"
    return name
