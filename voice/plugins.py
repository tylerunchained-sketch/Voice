"""Versioned plugin discovery. The panel can list engines without importing them."""
from importlib.metadata import entry_points
from typing import Literal, Protocol

Kind = Literal["asr", "tts", "agent", "channel", "extension"]

BUILTINS = {
    "tts": {"windows": "Windows 系统语音", "breeze": "Breeze TTS 2", "vits": "VITS · MeloTTS / Piper"},
    "asr": {"qwen3_asr": "Qwen3-ASR · 本地", "capswriter": "CapsWriter", "omni_30b": "Qwen3-Omni-30B",
            "transducer": "Zipformer · Transducer"},
    "agent": {"chat_api": "兼容 Chat Completions 的服务", "cli": "本机 Agent 命令行"},
    "channel": {"discord": "Discord", "qq": "QQ 机器人"},
}

KINDS = (*BUILTINS, "extension")


class ASR(Protocol):
    def transcribe(self, wav: bytes) -> str: ...


class TTS(Protocol):
    def synthesize(self, text: str, *, volume: int, rate: int) -> bytes: ...


class Agent(Protocol):
    def reply(self, text: str) -> str: ...


class Channel(Protocol):
    def deliver(self, text: str) -> None: ...


def _installed(kind: Kind):
    return entry_points(group=f"voice.v1.{kind}")


def names(kind: Kind) -> list[str]:
    return sorted(set(BUILTINS.get(kind, {})) | {entry.name for entry in _installed(kind)})


def label(kind: Kind, name: str) -> str:
    if (kind, name) == ("extension", "companion"):
        return "陪伴扩展"
    return BUILTINS.get(kind, {}).get(name, name)


def model_options(options):
    """Separate host timer preferences from settings that identify a model."""
    if "idle_minutes" not in options:
        return options
    return {k: v for k, v in options.items() if k != "idle_minutes"}


def same_model_spec(before, after):
    if before == after:
        return True
    if not isinstance(before, dict) or not isinstance(after, dict):
        return False
    return (dict(before, options=model_options(before.get("options", {})))
            == dict(after, options=model_options(after.get("options", {}))))


def load(kind: Kind, name: str):
    """Load only the selected engine. An ambiguous name must not select an arbitrary plugin."""
    matches = [entry for entry in _installed(kind) if entry.name == name]
    if name in BUILTINS.get(kind, {}):
        if matches:
            raise ValueError(f"{name} 是内置 {kind} 引擎的保留名称，请重命名冲突插件")
        if kind == "asr":
            if name == "transducer":
                from .onnx_models import Transducer
                return Transducer()
            if name == "qwen3_asr":
                from .qwen_asr import QwenRecognizer
                return QwenRecognizer()
            from .local_asr import LocalRecognizer
            return LocalRecognizer(name)
        if kind == "tts":
            if name == "vits":
                from .onnx_models import Vits
                return Vits()
            if name == "windows":
                from .windows import SystemVoice
                return SystemVoice()
            from .breeze import Breeze
            return Breeze()
        if kind == "agent":
            from .agents import ChatAPI, CommandAgent
            return ChatAPI() if name == "chat_api" else CommandAgent()
        if name == "qq":
            from .qq import QQ
            return QQ()
        from .discord import Discord
        return Discord()
    if not matches:
        raise ValueError(f"未安装 {kind} 插件 {name}")
    if len(matches) != 1:
        raise ValueError(f"存在重名插件 {kind}/{name}")
    return matches[0].load()()


def describe(kind: Kind, name: str) -> list[dict]:
    """Return configuration fields in the worker, without starting the engine."""
    engine = load(kind, name)
    fields = getattr(engine, "fields", None)
    result = list(fields()) if callable(fields) else []
    if kind in ("asr", "tts") and getattr(engine, "supports_idle_release", False) is True:
        result.append(dict(key="idle_minutes", section="资源", type="int", label="空闲释放（分钟）",
                           min=0, max=1440, default=0,
                           hint="0 保持加载。空闲后释放模型，下次使用时自动加载，首句会多等一会儿。只管理 Voice 启动的模型。"))
    return result


def describe_tts_skill(name: str, *, known: str = "") -> dict:
    """Return a TTS engine's declared protocol and native Skill without starting it."""
    from .tts_skill import protocol_for, skill_for, skill_tool_response

    engine = load("tts", name)
    display = label("tts", name)
    protocol = protocol_for(engine, name=name, label=display)
    skill = skill_for(engine, name=name, label=display)
    return skill_tool_response(protocol, skill, known=known)


def describe_asr_skill(name: str, *, known: str = "") -> dict:
    """Return an ASR engine's declared protocol and optional Skill without starting it."""
    from .asr_skill import protocol_for, skill_for, skill_tool_response

    engine = load("asr", name)
    display = label("asr", name)
    protocol = protocol_for(engine, name=name, label=display)
    skill = skill_for(engine, name=name, label=display)
    return skill_tool_response(protocol, skill, known=known)
