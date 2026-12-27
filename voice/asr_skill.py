"""Declarative ASR capability protocols, optional Skills, and per-session delta announcements."""
from __future__ import annotations

from dataclasses import dataclass, replace
from functools import lru_cache
from hashlib import sha256
import inspect
import json
from pathlib import Path
import re
from typing import Any

ASR_SKILL_PREFIX = "识别："
MAX_SKILL_BYTES = 65_536
DEFAULT_CHUNK_SECONDS = 25
_REVISION_HEADER = re.compile(r"^Skill 版本 `[0-9a-f]{12}`\n", re.M)


@lru_cache(maxsize=32)
def _compile_regex(pattern: str, flags: int = 0) -> re.Pattern[str]:
    return re.compile(pattern, flags)


@dataclass(frozen=True, slots=True)
class ASRProtocol:
    """Engine-declared ASR capabilities, cue format, and model-facing context."""

    engine: str = ""
    label: str = ""
    produces_cues: bool = False
    cue_format: str = ""
    cue_template: str = "[{cue}] "
    cue_pattern: str = ""
    neutral_cues: tuple[str, ...] = ()
    max_cue_chars: int = 36
    chunk_seconds: int = DEFAULT_CHUNK_SECONDS
    aliases: tuple[str, ...] = ()
    context_note: str = ""
    declared: bool = True

    def display_title(self) -> str:
        if self.label and self.engine and self.label != self.engine:
            return f"{self.label}（{self.engine}）"
        return self.label or self.engine or "当前语音识别引擎"

    def chunk_samples(self, rate: int = 16_000) -> int:
        return self.chunk_seconds * rate

    def format_cue(self, cue: str) -> str:
        return self.cue_template.replace("{cue}", cue)

    def effective_cue_format(self) -> str:
        if self.cue_format:
            return self.cue_format
        return self.cue_template.strip().replace("{cue}", "...") or "[...]"

    def compiled_cue_pattern(self) -> re.Pattern[str] | None:
        return _compile_regex(self.cue_pattern) if self.cue_pattern else None

    def state_revision(self, skill: "ASRSkill | None" = None) -> str:
        payload = json.dumps(
            {
                "engine": self.engine,
                "label": self.label,
                "declared": self.declared,
                "produces_cues": self.produces_cues,
                "cue_format": self.effective_cue_format() if self.produces_cues else "",
                "cue_template": self.cue_template if self.produces_cues else "",
                "context_note": self.context_note,
                "skill": skill.revision if skill is not None else "",
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        return sha256(payload.encode("utf-8")).hexdigest()[:12]

    def session_guidance(
        self,
        skill: "ASRSkill | None" = None,
        *,
        switched: bool = False,
        tool_available: bool = False,
    ) -> str:
        """Build a concise one-time context block for the first voice turn or an ASR switch."""
        title = self.display_title()
        header = f"语音识别已切换为 {title}" if switched else f"语音输入上下文（{title}）"
        extra = ""
        if skill is not None and len(skill.body) > 2000 and tool_available:
            entry = f'recall_context(topic=\'{ASR_SKILL_PREFIX}{{"action":"skill"}}\')'
            extra = (
                f" 如需查看该识别引擎的完整说明（版本 {skill.revision}），"
                f"可调用 {entry}（传 known={skill.revision} 核对版本）。"
            )
        if self.context_note:
            return f"[{header}：{self.context_note}{extra}]"
        if skill is not None and len(skill.body) <= 2000:
            return f"[{header}]\n{skill.body.strip()}"
        if not self.declared:
            if switched:
                body = (
                    f"后续语音经由 {title} 转译（该引擎未单独声明标注协议，"
                    f"若文本中附带识别语气标注，并非用户亲手输入，仅作语境参考）。{extra}"
                )
            else:
                body = (
                    f"当前语音经由 {title} 转译，口语转译可能存在同音误识别或标点偏差，请结合上下文自然理解。"
                    f"该引擎未单独声明标注协议，若文本中附带识别语气标注，并非用户亲手输入，仅作语境参考。{extra}"
                )
            return f"[{header}：{body}]"
        if self.produces_cues:
            fmt = self.effective_cue_format()
            if switched:
                body = (
                    f"后续语音会附带 {fmt} 语气或副语言标注，标注由识别模型根据声音判断，"
                    f"并非用户亲手输入，仅作理解语境的参考。{extra}"
                )
            else:
                body = (
                    f"当前语音经由 {title} 转译，并会在说话方式或情绪明显变化处附带 {fmt} 标注。"
                    f"这些标注由识别模型根据声音判断，并非用户亲手输入，仅作理解语境的参考；"
                    f"转译正文可能存在同音误识别，结合上下文自然理解即可。{extra}"
                )
            return f"[{header}：{body}]"
        if switched:
            body = (
                "后续语音为纯文本转译，不再附带语气或情绪标签；"
                "若文本中出现方括号等符号，属于正文内容而非语气标注。"
            )
        else:
            body = (
                f"当前语音经由 {title} 转译为纯文本，不附带语气或情绪标签；"
                "口语转译可能存在同音误识别或标点偏差，结合上下文自然理解即可。"
                "若文本中出现方括号等符号，属于正文内容而非语气标注。"
            )
        return f"[{header}：{body}{extra}]"

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "engine": self.engine,
            "label": self.label,
            "declared": self.declared,
            "produces_cues": self.produces_cues,
            "chunk_seconds": self.chunk_seconds,
        }
        if self.produces_cues:
            data["cue_format"] = self.effective_cue_format()
            data["cue_template"] = self.cue_template
            data["max_cue_chars"] = self.max_cue_chars
            if self.cue_pattern:
                data["cue_pattern"] = self.cue_pattern
            if self.neutral_cues:
                data["neutral_cues"] = list(self.neutral_cues)
        if self.aliases:
            data["aliases"] = list(self.aliases)
        if self.context_note:
            data["context_note"] = self.context_note
        return data


PLAIN_ASR_PROTOCOL = ASRProtocol()


@dataclass(frozen=True, slots=True)
class ASRSkill:
    """Loaded and hashed optional ASR Skill document."""

    engine: str
    label: str
    revision: str
    body: str
    source: str


def _skill_revision(body: str) -> str:
    content = _REVISION_HEADER.sub("", body, count=1)
    return sha256(content.encode("utf-8")).hexdigest()[:12]


@lru_cache(maxsize=16)
def _read_skill_file(path: Path, fingerprint: tuple[int, int, int]) -> tuple[str, str]:
    with path.open("rb") as stream:
        raw = stream.read(MAX_SKILL_BYTES + 1)
    if len(raw) > MAX_SKILL_BYTES:
        raise ValueError("ASR Skill 文档超过 64 KiB 上限")
    body = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    if not body.strip():
        raise ValueError("ASR Skill 文档为空")
    return _skill_revision(body), body


def _load_skill_path(path: Path, *, engine: str, label: str, source: str) -> ASRSkill:
    resolved = path.resolve(strict=True)
    if not resolved.is_file():
        raise ValueError("ASR Skill 路径不是普通文件")
    stat = resolved.stat()
    revision, body = _read_skill_file(resolved, (stat.st_ino, stat.st_mtime_ns, stat.st_size))
    return ASRSkill(engine=engine, label=label, revision=revision, body=body, source=source)


def _normalize_skill_text(text: str, *, engine: str, label: str, source: str) -> ASRSkill:
    encoded = text.encode("utf-8")
    if len(encoded) > MAX_SKILL_BYTES:
        raise ValueError("ASR Skill 正文超过 64 KiB 上限")
    body = text.replace("\r\n", "\n").replace("\r", "\n")
    if not body.strip():
        raise ValueError("ASR Skill 正文为空")
    return ASRSkill(engine=engine, label=label, revision=_skill_revision(body), body=body, source=source)


def _string_tuple(raw: Any, field: str, *, allow_empty_item: bool = False) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple, set, frozenset)) or not all(isinstance(item, str) for item in raw):
        raise ValueError(f"{field} 必须是字符串列表")
    cleaned = [item.strip() for item in raw]
    if not allow_empty_item and any(not item for item in cleaned):
        raise ValueError(f"{field} 不能包含空字符串")
    return tuple(dict.fromkeys(cleaned))


def validate_protocol(protocol: ASRProtocol) -> ASRProtocol:
    """Validate an ASRProtocol instance with the same rules as dict input."""
    if not isinstance(protocol, ASRProtocol):
        raise TypeError("asr_protocol() 必须返回字典或 ASRProtocol")
    if not isinstance(protocol.engine, str) or not isinstance(protocol.label, str):
        raise ValueError("engine 和 label 必须是字符串")
    if not isinstance(protocol.produces_cues, bool):
        raise ValueError("produces_cues 必须是布尔值")
    if not isinstance(protocol.cue_format, str) or len(protocol.cue_format) > 160:
        raise ValueError("cue_format 必须是长度不超过 160 的字符串")
    if (not isinstance(protocol.cue_template, str) or "{cue}" not in protocol.cue_template
            or "\n" in protocol.cue_template or "\r" in protocol.cue_template or len(protocol.cue_template) > 32):
        raise ValueError("cue_template 必须是包含 {cue} 且不含换行的短模板")
    if not isinstance(protocol.cue_pattern, str):
        raise ValueError("cue_pattern 必须是字符串")
    if protocol.cue_pattern:
        try:
            _compile_regex(protocol.cue_pattern)
        except re.error as error:
            raise ValueError(f"cue_pattern 不是有效正则表达式：{error}") from error
    if not isinstance(protocol.neutral_cues, tuple) or not all(isinstance(c, str) for c in protocol.neutral_cues):
        raise ValueError("neutral_cues 必须是字符串列表")
    if type(protocol.max_cue_chars) is not int or not 1 <= protocol.max_cue_chars <= 200:
        raise ValueError("max_cue_chars 必须在 1 到 200 之间")
    if type(protocol.chunk_seconds) is not int or not 4 <= protocol.chunk_seconds <= 120:
        raise ValueError("chunk_seconds 必须在 4 到 120 之间")
    if not isinstance(protocol.aliases, tuple) or not all(isinstance(a, str) and a.strip() for a in protocol.aliases):
        raise ValueError("aliases 必须是非空字符串列表")
    if not isinstance(protocol.context_note, str) or len(protocol.context_note) > 2000:
        raise ValueError("context_note 必须是长度不超过 2000 的字符串")
    return protocol


def protocol_from_dict(data: dict[str, Any], *, engine: str = "", label: str = "") -> ASRProtocol:
    """Validate and normalize a plugin-supplied asr_protocol() dictionary."""
    if not isinstance(data, dict):
        raise TypeError("asr_protocol() 必须返回字典或 ASRProtocol")
    resolved_engine = str(data.get("id") or data.get("engine") or engine).strip()
    resolved_label = str(data.get("label") or label or resolved_engine).strip()
    protocol = ASRProtocol(
        engine=resolved_engine,
        label=resolved_label,
        produces_cues=data.get("produces_cues", False),
        cue_format=str(data.get("cue_format", "")).strip() if isinstance(data.get("cue_format", ""), str) else data.get("cue_format"),
        cue_template=data.get("cue_template", "[{cue}] "),
        cue_pattern=data.get("cue_pattern", ""),
        neutral_cues=_string_tuple(data.get("neutral_cues"), "neutral_cues", allow_empty_item=True),
        max_cue_chars=data.get("max_cue_chars", 36),
        chunk_seconds=data.get("chunk_seconds", DEFAULT_CHUNK_SECONDS),
        aliases=_string_tuple(data.get("aliases"), "aliases"),
        context_note=data.get("context_note", "").strip() if isinstance(data.get("context_note", ""), str) else data.get("context_note"),
    )
    return validate_protocol(protocol)


def protocol_for(engine: Any, *, name: str = "", label: str = "") -> ASRProtocol:
    """Resolve the active ASRProtocol for an engine instance without starting it."""
    if engine is None:
        return replace(PLAIN_ASR_PROTOCOL, engine=name, label=label or name, declared=False)
    getter = getattr(engine, "asr_protocol", None)
    if callable(getter):
        if inspect.iscoroutinefunction(getter):
            raise TypeError("asr_protocol() 必须同步返回协议定义")
        raw = getter()
        if isinstance(raw, ASRProtocol):
            return validate_protocol(replace(raw, engine=raw.engine or name, label=raw.label or label or name))
        if raw is not None:
            return validate_protocol(protocol_from_dict(raw, engine=name, label=label))
    return replace(PLAIN_ASR_PROTOCOL, engine=name, label=label or name, declared=False)


def _auto_discover_skill(engine: Any, name: str) -> Path | None:
    """Allow third-party ASR packages to ship a sibling SKILL.md without extra boilerplate."""
    cls = engine if isinstance(engine, type) else type(engine)
    module_name = getattr(cls, "__module__", "")
    if not module_name or module_name.startswith("voice.") or module_name == "builtins":
        return None
    try:
        source_file = inspect.getsourcefile(cls) or inspect.getfile(cls)
    except (OSError, TypeError):
        return None
    if not source_file:
        return None
    root = Path(source_file).resolve().parent
    candidates = [root / "SKILL.md"]
    if name:
        candidates.append(root / "skills" / name / "SKILL.md")
    for candidate in candidates:
        try:
            if candidate.is_file() and candidate.resolve(strict=True) == candidate:
                return candidate
        except OSError:
            continue
    return None


def skill_for(engine: Any, *, name: str = "", label: str = "", strict: bool = False) -> ASRSkill | None:
    """Load the optional ASR Skill for an engine instance, if declared or bundled."""
    if engine is None:
        return None
    resolved_label = label or name
    getter = getattr(engine, "asr_skill", None)
    if callable(getter):
        if inspect.iscoroutinefunction(getter):
            raise TypeError("asr_skill() 必须同步返回 Skill 路径或正文")
        raw = getter()
        if raw is None:
            return None
        if isinstance(raw, ASRSkill):
            if not isinstance(raw.body, str):
                if strict:
                    raise TypeError("ASRSkill.body 必须是字符串")
                return None
            try:
                source = raw.source if isinstance(raw.source, str) and raw.source.strip() else (
                    "builtin" if getattr(type(engine), "__module__", "").startswith("voice.") else "plugin"
                )
                return _normalize_skill_text(
                    raw.body,
                    engine=raw.engine or name,
                    label=raw.label or resolved_label,
                    source=source,
                )
            except ValueError:
                if strict:
                    raise
                return None
        if isinstance(raw, Path):
            try:
                source = "builtin" if getattr(type(engine), "__module__", "").startswith("voice.") else "plugin"
                return _load_skill_path(raw, engine=name, label=resolved_label, source=source)
            except (OSError, RuntimeError, ValueError):
                if strict:
                    raise
                return None
        if isinstance(raw, str):
            try:
                source = "builtin" if getattr(type(engine), "__module__", "").startswith("voice.") else "plugin"
                return _normalize_skill_text(raw, engine=name, label=resolved_label, source=source)
            except ValueError:
                if strict:
                    raise
                return None
        if strict:
            raise TypeError("asr_skill() 必须返回 Path、str 或 None")
        return None

    discovered = _auto_discover_skill(engine, name)
    if discovered is not None:
        try:
            return _load_skill_path(discovered, engine=name, label=resolved_label, source="file")
        except (OSError, RuntimeError, ValueError):
            if strict:
                raise
            return None
    return None


def skill_tool_response(
    protocol: ASRProtocol,
    skill: ASRSkill | None,
    *,
    known: str = "",
    next_protocol: ASRProtocol | None = None,
) -> dict[str, Any]:
    """Build the structured JSON response for VoiceCtl asr-skill or recall_context('识别：...')."""
    if not isinstance(known, str):
        raise ValueError("known 必须是字符串版本号。")
    result: dict[str, Any] = {
        "ok": True,
        "engine": protocol.engine,
        "label": protocol.label or protocol.engine,
        "protocol": protocol.to_dict(),
        "state_revision": protocol.state_revision(skill),
        "has_skill": skill is not None,
    }
    if next_protocol is not None and next_protocol.engine and next_protocol.engine != protocol.engine:
        result["next_engine"] = next_protocol.engine
        result["next_label"] = next_protocol.label or next_protocol.engine
    if skill is not None:
        result["revision"] = skill.revision
        result["source"] = skill.source
        if known and known == skill.revision:
            result["unchanged"] = True
        else:
            result["skill"] = skill.body
    else:
        result["guidance"] = protocol.session_guidance(None)
    return result


def handle_recall_topic(
    topic: str,
    protocol: ASRProtocol,
    skill: ASRSkill | None,
    *,
    next_protocol: ASRProtocol | None = None,
) -> dict[str, Any]:
    """Validate and dispatch a recall_context topic starting with '识别：'."""
    try:
        raw = json.loads(topic[len(ASR_SKILL_PREFIX):])
        if not isinstance(raw, dict):
            raise ValueError("识别 Skill 查询需要 JSON 对象。")
        if raw.get("action") != "skill" or raw.keys() - {"action", "known"}:
            raise ValueError("识别查询仅支持 action=\"skill\" 与可选版本号 known。")
        known = raw.get("known", "")
        if not isinstance(known, str):
            raise ValueError("known 必须是字符串版本号。")
        return skill_tool_response(protocol, skill, known=known, next_protocol=next_protocol)
    except (json.JSONDecodeError, UnicodeError):
        return {"ok": False, "error": "识别查询不是有效 JSON。"}
    except ValueError as error:
        return {"ok": False, "error": str(error)}


@dataclass(frozen=True, slots=True)
class PendingASRAnnouncement:
    """Epoch-fenced announcement ticket so mid-turn resets/compactions cannot be overwritten."""

    session_key: Any
    profile_id: str
    state: tuple[str, str]
    steady_guidance: str
    profile_epoch: int
    global_epoch: int


class ASRSessionTracker:
    """Track the last ASR state announced to each real conversation session/thread."""

    def __init__(self) -> None:
        self._announced: dict[Any, tuple[str, str]] = {}
        self._profile_epochs: dict[str, int] = {}
        self._global_epoch = 0

    def announced(self, session_key: Any) -> tuple[str, str] | None:
        return self._announced.get(session_key)

    @staticmethod
    def _profile_of(session_key: Any) -> str:
        if isinstance(session_key, tuple) and session_key:
            return str(session_key[0])
        return str(session_key)

    def pending(
        self,
        session_key: Any,
        protocol: ASRProtocol | None,
        skill: ASRSkill | None = None,
        *,
        tool_available: bool = False,
    ) -> tuple[str, PendingASRAnnouncement] | None:
        if protocol is None:
            return None
        target = (protocol.engine, protocol.state_revision(skill))
        if self._announced.get(session_key) == target:
            return None
        switched = session_key in self._announced
        guidance = protocol.session_guidance(skill, switched=switched, tool_available=tool_available)
        if not guidance:
            return None
        steady = (
            protocol.session_guidance(skill, switched=False, tool_available=tool_available)
            if switched
            else guidance
        )
        profile_id = self._profile_of(session_key)
        ticket = PendingASRAnnouncement(
            session_key=session_key,
            profile_id=profile_id,
            state=target,
            steady_guidance=steady or guidance,
            profile_epoch=self._profile_epochs.get(profile_id, 0),
            global_epoch=self._global_epoch,
        )
        return guidance, ticket

    def commit(self, ticket: PendingASRAnnouncement | None) -> bool:
        if ticket is None:
            return False
        if (ticket.global_epoch != self._global_epoch
                or ticket.profile_epoch != self._profile_epochs.get(ticket.profile_id, 0)):
            return False
        self._announced[ticket.session_key] = ticket.state
        return True

    def reset(self, profile_id: str | None = None) -> None:
        if profile_id is None:
            self._announced.clear()
            self._global_epoch += 1
        else:
            for key in [k for k in self._announced if self._profile_of(k) == profile_id]:
                del self._announced[key]
            self._profile_epochs[profile_id] = self._profile_epochs.get(profile_id, 0) + 1
