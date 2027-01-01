"""Incremental separation of visible Markdown and Voice Protocol v2 speech."""

import json
import re
from copy import copy
from dataclasses import dataclass, replace

from .breeze_protocol import (
    BREEZE_CHINESE_REACTIONS as CHINESE_REACTIONS,
    BREEZE_COMPACT_PROMPT as CONTINUOUS_DELIVERY_CONTEXT,
    BREEZE_PROTOCOL,
    breeze_delivery_label as delivery_label,
)
from .models import SpeechPiece
from .tts_skill import CueReaction, PLAIN_PROTOCOL, TTSProtocol


_MUTE = re.compile(r"speak\s*:\s*mute", re.I)
_SCRIPT = re.compile(r"speak(?:\s*:\s*|\s*\r?\n)(.+)", re.I | re.S)
_SCRIPT_DIRECTION = re.compile(r"\s*direction\s*:", re.I)
_NEXT_CUE = re.compile(r"[ \t]*<!--\s*cue\s*:", re.I)
_V2_SETTINGS_DIRECTIVE = re.compile(r"v2-settings\s*:\s*(\{[\s\S]*\})", re.I)
_V2_REMINDER_DIRECTIVE = re.compile(r"\s*v2-reminder(?=\s|:|$)\s*", re.I)
_REMINDER_COMMENT_TOKENS = re.compile(r'\\[\s\S]|"|-->')
_ALLOWED_V2_SETTING_KEYS = frozenset({"effort", "model", "provider", "profile_id", "new_session"})
_ALLOWED_V2_PROVIDERS = frozenset({"agy", "claude", "codex"})
_FENCE = re.compile(r" {0,3}(\x60{3,}|~{3,})")
# "/" only opens an address before ASCII ("/etc/hosts"); "头发/衣角" is ordinary prose.
_ADDRESS = re.compile(r"(?:https?://|file://|www\.|[A-Za-z]:[\\/]|\\\\|\.{1,2}[\\/]|/[A-Za-z0-9_.]|~/)", re.I)
_ADDRESS_END = re.compile(r"""[\s<>"'\x60，。！？、；：）》」”】)\]]""")
_ADDRESS_PREFIXES = ("https://", "http://", "file://", "www.", "\\\\", "./", "../", "~/")
_MAX_ADDRESS_PREFIX = max(map(len, _ADDRESS_PREFIXES))
_LINE_MARKER = re.compile(r"[ \t]*(?:[-+*]|\d{1,9}[.)])[ \t]+")  # nested items keep their text
_CJK = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af\U00020000-\U000323af]")
# Only plain Han text can use a shorter first clause. Quotes, directions,
# links and markup cannot count towards the six-character minimum.
_OPENING_CLAUSE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]{6,9}[，；,;]")
_STRONG = "。！？；!?;\n"
_CLAUSE = "，、：,:—"
_ABBREVIATION = re.compile(r"(?:\b(?:mr|mrs|ms|dr|prof|st|vs|etc)|\b[a-z])\.$", re.I)
_ASCII_ATOM = re.compile(r"[A-Za-z0-9_.-]+(?:[\\/][A-Za-z0-9_.-]*)*")
# UUIDs and long hex hashes sound like noise when read aloud.
_HEX_ID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9a-fA-F]{16,}")
_PIPE_TABLE = re.compile(r" {0,3}\|")
# "---" / "***" / "===" rules (and setext underlines) are layout, never speech.
_RULE_LINE = re.compile(r" {0,3}([-*_=])(?:[ \t]*\1){2,}[ \t]*(?:\n|$)")
_RULE_PREFIX = re.compile(r" {0,3}([-*_=])(?:[ \t]*\1)*[ \t]*")
# Brackets left empty once skipped code is gone: "main.py（ ）".
_EMPTY_BRACKETS = re.compile(r"[（(【\[][\s，,、]*[）)】\]]")
_CODE_CHARS = re.compile(r"[_./\\:=<>()\[\]{}@#$%^&*|;,\"'~+\-]")
_MARKUP_LIMIT = 4096
_REMINDER_MARKUP_LIMIT = 8192  # 500 characters can occupy 6000 JSON-escaped bytes.


@dataclass(frozen=True, slots=True)
class ParsedDelta:
    visible: str
    pieces: tuple[SpeechPiece, ...]


def is_model_allowed_for_provider(provider: str, model: str | None) -> bool:
    """Use the same ID syntax and provider families as the Discord settings client."""
    if model is None:
        return True
    if not isinstance(model, str):
        return False
    model = model.strip()
    if model and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,99}", model):
        return False
    model, provider = model.casefold(), provider.casefold()
    if provider == "claude":
        return not model or model.startswith("claude")
    if provider == "codex":
        return not model or re.match(r"gpt-[a-z0-9]", model) is not None
    return not (provider == "agy" and model.startswith(("claude", "gpt")))


def sanitize_model_for_provider(provider: str, model: str | None) -> str:
    return (model or "").strip() if is_model_allowed_for_provider(provider, model) else ""


def _readable_code(literal: str) -> bool:
    """Inline code that is just words or a number (`調査中`, `Breeze TTS 2`, `2.5`) is read aloud;
    identifiers, paths, commands and long snippets are skipped."""
    return bool(re.fullmatch(r"\d+(?:\.\d+)?%?", literal)) or (
        0 < len(literal) <= 24 and not _CODE_CHARS.search(literal) and not _HEX_ID.fullmatch(literal)
    )


def contains_vocal_cue(text: str, *, protocol: TTSProtocol | None = None) -> bool:
    return (protocol or BREEZE_PROTOCOL).contains_vocal_cue(text)


def cue_directive(tag: str, *, protocol: TTSProtocol | None = None) -> str | None:
    return (protocol or BREEZE_PROTOCOL).cue_directive(tag)


def starts_with_vocal_event(text: str, *, protocol: TTSProtocol | None = None) -> bool:
    """Whispering changes delivery; sighs, laughs and similar sounds occupy their own time."""
    return (protocol or BREEZE_PROTOCOL).starts_with_vocal_event(text)


def plan_chat_pieces(text: str, *, protocol: TTSProtocol | None = None) -> tuple[list[SpeechPiece], bool]:
    """Desktop adds replacement scripts and late mute to the streaming parser."""
    parser = VoiceProtocolParser(desktop=True, protocol=protocol)
    pieces = (*parser.feed(text).pieces, *parser.finish().pieces)
    if parser.scripts and not parser.muted:
        script = "\n\n".join(parser.scripts)
        parser = VoiceProtocolParser(protocol=protocol)
        pieces = (*parser.feed(script).pieces, *parser.finish().pieces)
    return ([], True) if parser.muted else (list(pieces), False)


def plan_chat_speech(text: str, *, protocol: TTSProtocol | None = None) -> tuple[list[str], bool]:
    pieces, muted = plan_chat_pieces(text, protocol=protocol)
    return [piece.text for piece in pieces], muted


class VoiceProtocolParser:
    """Consume arbitrary deltas, holding only structures that need lookahead."""

    def __init__(self, *, desktop: bool = False, protocol: TTSProtocol | None = None) -> None:
        self._protocol = protocol if protocol is not None else PLAIN_PROTOCOL
        self.scripts: list[str] | None = [] if desktop else None
        self._weight = 0
        self._stream_target = 0
        self.muted = False
        self.settings_patch: dict[str, str] = {}
        self.reminder_ops: list[dict] = []
        self._started = False
        self._first = True
        self._direction = self._protocol.default_direction
        self._tone_left = 0
        self._last_had_tone = False
        self._before_cue: SpeechPiece | None = None
        self._cue_seed: int | None = None
        self._pace_long_sigh = False
        self._tight_cue = False
        self._pending = ""
        self._speech = ""
        self._nospeak = 0
        self._core = 0
        self._fence: str | None = None
        self._line_start = True
        self._technical_line = False
        self._in_list = False
        self._previous = "\n"
        self._finished = False
        self._discard_comment = False

    def feed(self, delta: str, *, flush_opening: bool = False, stream_target: int = 0,
             reviewed: bool = False, clause_end: str = "") -> ParsedDelta:
        if self._finished:
            raise RuntimeError("Voice Protocol stream is already finished")
        self._pending += delta
        # Companion can defer a display comma while already knowing the word
        # is complete. Keep normal address lookahead for arbitrary deltas.
        boundary = reviewed and clause_end in ("，", "；", ",", ";")
        # Companion already reviewed this prefix and held its comma for display.
        # Lower only this chunk's threshold, leaving later sentences intact.
        if (boundary and self._first and stream_target == 30
                and _OPENING_CLAUSE.fullmatch(self._pending.strip() + clause_end)):
            stream_target = 18  # Six Han characters at three units each.
        self._stream_target = stream_target
        parsed = self._parse(final=False, reviewed=reviewed, clause_boundary=boundary)
        if stream_target and not self._pending and not self._tone_left:
            pieces = list(parsed.pieces)
            self._release_stop(pieces)
            if clause_end and self._weight + 1 >= stream_target:
                self._say(clause_end, pieces, " ")
            return ParsedDelta(parsed.visible, tuple(pieces))
        if (flush_opening and not self._tone_left and not self._pending and not parsed.pieces and parsed.visible
                and parsed.visible.rstrip(" *_~`").endswith(("。", "！", "？", "!", "?", "."))):
            pieces = []
            self._release_stop(pieces)
            self._emit(pieces)
            return ParsedDelta(parsed.visible, tuple(pieces))
        return parsed

    def pending_pieces(self, tail: str = "") -> tuple[SpeechPiece, ...]:
        """Snapshot the unsent speech without committing an incomplete parser token."""
        snapshot = copy(self)
        if self.scripts is not None:
            snapshot.scripts = self.scripts.copy()
        snapshot.settings_patch = dict(self.settings_patch)
        snapshot.reminder_ops = list(self.reminder_ops)
        return (snapshot.feed(tail).pieces if tail else ()) + snapshot.finish().pieces

    def take_reminder_ops(self) -> list[dict]:
        ops, self.reminder_ops = self.reminder_ops, []
        return ops

    def finish(self) -> ParsedDelta:
        if self._finished:
            return ParsedDelta("", ())
        self._finished = True
        return self._parse(final=True)

    def _release_stop(self, pieces: list[SpeechPiece], following: str = "") -> None:
        if self._before_cue is not None:
            piece = self._before_cue
            self._before_cue = None
            if self._protocol.before_sigh_ellipsis and following == "[叹气]":
                # Give Breeze room to finish the last syllable before the breath.
                piece = replace(piece, text=piece.text[:-1] + "……")
            pieces.append(piece)

    def _emit(self, pieces: list[SpeechPiece], *, check_cue: bool = False) -> None:
        text = _EMPTY_BRACKETS.sub("", " ".join(self._speech.split()))
        text = re.sub(r" +([，。！？、；：])", r"\1", text).strip()
        if text and (any(c.isalnum() for c in text) or self._protocol.contains_vocal_cue(text)):
            text = self._protocol.normalize_emitted_text(text)
            piece = SpeechPiece(text, core_point=self._core > 0, direction=self._direction,
                                cue_seed=self._cue_seed, pace_long_sigh=self._pace_long_sigh)
            if check_cue and self._protocol.before_sigh_ellipsis and text.endswith("。"):
                self._before_cue = piece
            else:
                pieces.append(piece)
            self._last_had_tone = self._direction != self._protocol.default_direction
            self._first = False
            self._direction = self._protocol.default_direction
            self._tone_left = 0
        self._speech = ""
        self._weight = 0
        self._tight_cue = False
        self._cue_seed = None
        self._pace_long_sigh = False

    def _trim_speech_space(self) -> None:
        trimmed = self._speech.rstrip()
        self._weight -= len(self._speech) - len(trimmed)
        self._speech = trimmed

    def _say(self, token: str, pieces: list[SpeechPiece], following: str = "", *,
             reaction: CueReaction | None = None, before_cue: bool = False) -> None:
        if not token or self.muted or self._nospeak or self._technical_line:
            return
        if self._before_cue is not None and not token.isspace():
            self._release_stop(pieces, token)
        if token == "\n":
            paragraph = self._speech.rstrip()
            if paragraph and paragraph[-1] in _STRONG + _CLAUSE + ".…":
                self._weight += len(paragraph) + 1 - len(self._speech)
                self._speech = paragraph + " "
                return
            self._emit(pieces)
            return
        if (not self._speech and (token.isspace() or token in _STRONG + _CLAUSE + ".…")
                and not (self._stream_target and token == "…")):
            return
        # Markdown labels and inline words can arrive as entire tokens. Apply the
        # same hard bound as prose, keeping normal vocal cues intact.
        max_weight = self._protocol.max_piece_weight
        cost = len(token) + 2 * len(_CJK.findall(token))
        if len(token) > 1 and self._weight + cost > max_weight:
            if cost <= max_weight:
                self._emit(pieces)
            else:
                for i, char in enumerate(token):
                    self._say(char, pieces, token[i + 1:i + 2])
                return
        if self._tight_cue and not token.isspace():
            if _CJK.match(token):
                self._trim_speech_space()
            self._tight_cue = False
        if reaction:
            # Engine-specific cue pacing (e.g. Breeze short/long sigh contrast).
            if reaction.compact and self._speech.rstrip().endswith(("。", "！", "？")):
                self._trim_speech_space()
                self._tight_cue = True
                if reaction.pace_long_sigh:
                    prefix = self._speech[:-1]
                    self._pace_long_sigh = bool(
                        _CJK.search(prefix) and not self._protocol.contains_vocal_cue(prefix)
                        and not re.search(r"[。！？!?；;，,：:、…—.]", prefix)
                    )
            if reaction.seed is not None:
                self._cue_seed = reaction.seed
        self._speech += token
        self._weight += cost
        self._started |= any(c.isalnum() for c in token)
        if self._weight >= max_weight:
            self._emit(pieces)
            return
        if len(token) != 1:
            return
        period = token == "." and (
            (not following or following.isspace() or following in "\"'”’」）)]")
            and not _ABBREVIATION.search(self._speech)
        )
        if self._tone_left:
            # Keep a two-sentence aside together, still respecting the hard limit above.
            if self._stream_target and token in "。！？!?" and following and following in "。！？!?”’」』":
                return
            closed = self._stream_target and token in "”’」』" and self._previous in "。！？!?."
            if closed or ((token in "。！？!?" or period)
                          and (self._stream_target or self._previous not in "。！？!?.")):
                self._tone_left -= 1
                if not self._tone_left:
                    self._emit(pieces)
            return
        if self._stream_target:
            # Keep quoted punctuation, ellipses and paired reactions together.
            closed = token in "”’」』" and self._previous in "。！？!?."
            terminal = token in _STRONG or period or closed
            clause = token in "，；" or token in ",;" and following.isspace()
            if terminal and (before_cue or following and following[0] in "。！？!?.…”’」』"):
                return
            if (terminal and self._weight >= self._stream_target // 3
                    or clause and self._weight >= self._stream_target):
                self._emit(pieces, check_cue=token == "。")
            return
        target = 210 if self._first else 420
        if ((self._weight >= target and (token in _STRONG or period))
                or (self._weight >= 510 and token in _CLAUSE)
                or (self._weight >= 540 and token.isspace())):
            # At long Chinese sentence breaks, look ahead just to the next spoken token.
            self._emit(pieces, check_cue=token == "。")

    def _comment(self, body: str, pieces: list[SpeechPiece]) -> None:
        raw_body = body.strip()
        tag = raw_body.lower()
        if self._before_cue is not None and not self._protocol.accepts_comment(raw_body):
            self._release_stop(pieces)
        if self._reminder_comment(body):
            return
        if tag == "nospeak":
            self._say(" ", pieces)
            self._nospeak += 1
        elif tag == "/nospeak":
            self._nospeak = max(0, self._nospeak - 1)
        elif tag == "core":
            self._emit(pieces)
            self._core += 1
        elif tag == "/core" and self._core:
            self._emit(pieces)
            self._core -= 1
        elif (resolved := self._protocol.resolve_tone(raw_body)) is not None:
            # Keep the base voice and scope any inflection to this aside.
            if self._nospeak or self._technical_line or self.muted or self._tone_left:
                return
            preceding = self._speech.rstrip(" \t\r\n”’」』）】)\"'")
            if preceding and not preceding.endswith(("。", "！", "？", ".", "!", "?", "…")):
                return
            if preceding:
                self._emit(pieces)
            if self._protocol.allow_consecutive_tones or not self._last_had_tone:
                self._direction, self._tone_left = resolved
        elif cue := self._protocol.cue_directive(raw_body):
            if self._speech and not self._speech[-1].isspace():
                self._say(" ", pieces)
            reaction = self._protocol.reaction_for(cue)
            self._say(reaction.tag if reaction else cue, pieces, reaction=reaction)
            self._say(" ", pieces)
        elif (settings_match := _V2_SETTINGS_DIRECTIVE.fullmatch(body.strip())) is not None:
            try:
                raw_patch = json.loads(settings_match.group(1))
            except ValueError:
                raw_patch = None
            if isinstance(raw_patch, dict):
                for key, value in raw_patch.items():
                    if key not in _ALLOWED_V2_SETTING_KEYS:
                        continue
                    if key == "new_session":
                        if value is True or (isinstance(value, str) and value.strip().lower() in ("true", "1", "yes")):
                            self.settings_patch[key] = "true"
                    elif isinstance(value, str) and (key != "provider" or value.strip() in _ALLOWED_V2_PROVIDERS):
                        self.settings_patch[key] = value.strip()
                provider = self.settings_patch.get("provider")
                if provider and not is_model_allowed_for_provider(provider, self.settings_patch.get("model")):
                    del self.settings_patch["model"]
        elif not self._technical_line and not self._nospeak:
            if _MUTE.fullmatch(tag) and (not self._started or self.scripts is not None):
                self.muted = True
            elif self.scripts is not None and (script := _SCRIPT.fullmatch(body.strip())):
                lines = [line for line in script[1].splitlines() if not _SCRIPT_DIRECTION.match(line)]
                if spoken := "\n".join(lines).strip():
                    self.scripts.append(spoken)

    def _reminder_comment(self, body: str, *, complete: bool = True) -> bool:
        body = body.strip()
        match = _V2_REMINDER_DIRECTIVE.match(body)
        if match is None:
            return False
        try:
            suffix = body[match.end():]
            op = json.loads(suffix[1:]) if complete and suffix.startswith(":") else None
        except (ValueError, RecursionError):
            op = None
        self.reminder_ops.append(op if isinstance(op, dict) else {"_invalid_reminder_json": True})
        return True

    @staticmethod
    def _reminder_end(data: str, start: int, first_end: int, limit: int, final: bool) -> int:
        in_string = False
        for token in _REMINDER_COMMENT_TOKENS.finditer(data, start, limit + 3):
            if token[0] == '"':
                in_string = not in_string
            elif token[0] == "-->" and not in_string:
                return token.start()
        # A malformed, unbalanced JSON string still falls back to the HTML
        # comment boundary at EOF or when the parser's lookahead limit is reached.
        return first_end if final or len(data) > limit else -1

    def _parse(self, *, final: bool, reviewed: bool = False, clause_boundary: bool = False) -> ParsedDelta:
        visible: list[str] = []
        pieces: list[SpeechPiece] = []
        data = self._pending
        i = 0
        while i < len(data):
            c = data[i]
            remaining = data[i:]
            if self._discard_comment:
                end = data.find("-->", i)
                if end < 0:
                    i = len(data) if final else max(i, len(data) - 2)
                    break
                self._discard_comment = False
                i = end + 3
                continue
            if self._line_start:
                fence = _FENCE.match(remaining)
                if not final and re.fullmatch(r" {0,3}(?:\x60*|~*)", remaining):
                    break
                if fence:
                    self._release_stop(pieces)
                    eol = data.find("\n", i)
                    if eol == -1 and not final and len(remaining) <= _MARKUP_LIMIT:
                        break
                    end = len(data) if eol == -1 else eol + 1
                    mark = fence[1]
                    if self._fence is None:
                        self._emit(pieces)
                        self._fence = mark
                    elif (mark[0] == self._fence[0] and len(mark) >= len(self._fence)
                          and not data[i + fence.end():end].strip()):
                        self._fence = None
                    visible.append(data[i:end])
                    self._previous = "\n" if eol >= 0 else data[end - 1]
                    i = end
                    continue
                if not final and self._fence is None and (
                    re.fullmatch(r"[ \t]*(?:[-+*]|\d{1,9}[.)]?)?", remaining) or _RULE_PREFIX.fullmatch(remaining)
                ):
                    break  # indentation, a list marker or a "---" rule is still arriving
                rule = self._fence is None and bool(_RULE_LINE.match(remaining))
                marker = _LINE_MARKER.match(remaining) if self._fence is None and not rule else None
                indented = remaining.startswith(("    ", "\t"))
                if self._fence is None and not remaining.lstrip(" \t").startswith("\n"):
                    # Indented text under a list item is a continuation, not an indented code block.
                    self._in_list = bool(marker) or (indented and self._in_list)
                self._technical_line = self._fence is None and (
                    rule or (indented and not marker and not self._in_list) or bool(_PIPE_TABLE.match(remaining))
                )
                if marker:
                    visible.append(marker[0])
                    i += marker.end()
                    self._line_start = False
                    self._previous = " "
                    continue

            if self._fence is None:
                if remaining.startswith("<!--"):
                    end = data.find("-->", i + 4)
                    reminder = _V2_REMINDER_DIRECTIVE.match(data, i + 4)
                    limit = _REMINDER_MARKUP_LIMIT if reminder else _MARKUP_LIMIT
                    if reminder and end != -1:
                        end = self._reminder_end(data, reminder.end(), end, i + limit, final)
                    if end == -1:
                        if not final and len(remaining) <= limit:
                            break
                        self._reminder_comment(remaining[4:], complete=False)
                        if final:
                            i = len(data)
                        else:
                            self._discard_comment = True
                            i = len(data) - 2
                        continue
                    # A complete desktop script can be longer than streaming lookahead.
                    if end - i <= limit or (self.scripts is not None and data[i + 4:end].lstrip().lower().startswith("speak")):
                        self._comment(data[i + 4:end], pieces)
                    else:
                        self._reminder_comment(data[i + 4:end], complete=False)
                    i = end + 3
                    continue
                if c == "<" and not final and "<!--".startswith(remaining):
                    break
                if c == "\x60":
                    run = len(remaining) - len(remaining.lstrip("\x60"))
                    closing = re.search(r"(?<!\x60)\x60{%d}(?!\x60)" % run, remaining[run:])
                    if (closing is None or run + closing.end() == len(remaining)) and not final:
                        if "\n" not in remaining and len(remaining) <= _MARKUP_LIMIT:
                            break
                    if closing:
                        end = i + run + closing.end()
                        token = data[i:end]
                        visible.append(token)
                        literal = token[run:-run].strip()
                        self._say(
                            literal if self._protocol.fullmatch_inline_cue(literal) or _readable_code(literal) else " ",
                            pieces,
                        )
                        self._previous = "\x60"
                        self._line_start = False
                        i = end
                        continue
                if c in "[!(":
                    parsed = self._brackets(remaining, final)
                    if parsed is None:
                        break
                    end, spoken = parsed
                    if end:
                        token = remaining[:end]
                        visible.append(token)
                        self._say(spoken, pieces)
                        self._previous = token[-1]
                        self._line_start = False
                        i += end
                        continue
                if not self._previous.isascii() or not self._previous.isalnum():
                    if _ADDRESS.match(remaining):
                        stop = _ADDRESS_END.search(remaining)
                        if stop is None and not final and len(remaining) <= _MARKUP_LIMIT:
                            break
                        end = stop.start() if stop else len(remaining)
                        address = remaining[:end].rstrip(".,!?;:")
                        if address:
                            visible.append(address)
                            self._say(" ", pieces)
                            self._previous = address[-1]
                            self._line_start = False
                            i += len(address)
                            continue
                    atom = _ASCII_ATOM.match(remaining)
                    if atom:
                        if atom.end() == len(remaining) and not (final or clause_boundary) and atom.end() <= _MARKUP_LIMIT:
                            break
                        relative = atom[0].rstrip(".")
                        if "\\" in relative or relative.count("/") >= 2 or (
                            "/" in relative and "." in relative.rsplit("/", 1)[-1]
                        ) or _HEX_ID.fullmatch(relative):
                            visible.append(relative)
                            self._say(" ", pieces)
                            self._previous = relative[-1]
                            self._line_start = False
                            i += len(relative)
                            continue
                    if not (final or clause_boundary) and len(remaining) <= _MAX_ADDRESS_PREFIX and (
                        any(prefix.startswith(remaining.lower()) for prefix in _ADDRESS_PREFIXES)
                        or re.fullmatch(r"[A-Za-z]:?|/", remaining)
                    ):
                        break
                # A raw delta can split a punctuation run, closing quote, or following cue comment.
                # Companion already inspected the following character.
                if not final and self._stream_target and c in "。！？!?" and (
                    self._protocol.cues or self._protocol.cue_pattern
                ):
                    tail = data[i + 1:].lstrip(" \t")
                    if len(remaining) <= _MARKUP_LIMIT and (
                        (not tail and not reviewed)
                        or (tail and ("<!--".startswith(tail) or (tail.startswith("<!--") and "-->" not in tail)))
                    ):
                        break
                if (not final and len(remaining) == 1 and
                        (c == "." or self._stream_target and not reviewed and c in "。！？!?")):
                    break

            visible.append(c)
            if self._fence is None and c not in "*_~#>\x60":
                before_cue = bool(
                    self._stream_target and c in "。！？!?" and self._has_following_cue(data, i + 1)
                )
                self._say(c, pieces, remaining[1:2], before_cue=before_cue)
            self._previous = c
            self._line_start = c == "\n"
            if self._line_start:
                self._technical_line = False
            i += 1

        self._pending = data[i:]
        if final:
            self._release_stop(pieces)
            self._emit(pieces)
        return ParsedDelta("".join(visible), tuple(pieces))

    def _has_following_cue(self, data: str, pos: int) -> bool:
        if not self._protocol.cues and not self._protocol.cue_pattern:
            return False
        if not _NEXT_CUE.match(data, pos):
            return False
        start = data.find("<!--", pos)
        end = data.find("-->", start + 4)
        if end < 0:
            return False
        return self._protocol.cue_directive(data[start + 4:end]) is not None

    def _brackets(self, text: str, final: bool) -> tuple[int, str] | None:
        if text.startswith("!(") or (text.startswith("!") and not text.startswith("![")):
            return None if text == "!" and not final else (0, "")
        image = text.startswith("![")
        cue = self._protocol.match_inline_cue(text)
        if cue:
            return cue.end(), cue[0]
        if text.startswith("("):
            # Hold a potential vocal cue without delaying ordinary parentheses.
            prefixes = self._protocol.inline_paren_prefixes
            if prefixes:
                prefix = text[1:].lower()
                possible = any(name.startswith(prefix) or prefix.startswith(name) for name in prefixes)
                if possible and ")" not in text and "\n" not in text and not final and len(text) <= _MARKUP_LIMIT:
                    return None
            return 0, ""
        close = text.find("]")
        if close < 0 or close + 1 == len(text):
            if not final and "\n" not in text and len(text) <= _MARKUP_LIMIT:
                return None
            return 0, ""
        if text[close + 1] != "(":
            return 0, ""
        depth = 1
        for i in range(close + 2, min(len(text), _MARKUP_LIMIT)):
            if text[i] == "(":
                depth += 1
            elif text[i] == ")":
                depth -= 1
                if depth == 0:
                    label = re.sub(r":\d+(?:-\d+)?$", "", text[1:close])  # file.py:42 -> file.py
                    if _ADDRESS.match(label):
                        label = ""
                    return i + 1, " " if image else re.sub(r"[*_~\x60]+", "", label)
        if not final and "\n" not in text and len(text) < _MARKUP_LIMIT:
            return None
        return 0, ""


# ---------------------------------------------------------------------------
# Spoken control commands ("切到 Opus 5.5，帮我想一下这个")
#
# The parser is deliberately conservative.  Sound-alike aliases that the real ASR logs
# produce (第一次考 / 高四考 / cloud / opo / opnsense ...) are only honoured in the
# *argument position of an explicit leading switch verb* (or an equivalent whole-sentence
# command phrase).  Ordinary narration containing the same words never matches.
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class VoiceCommand:
    """A spoken control command: settings to apply first, then the question left over."""

    settings_patch: dict
    remainder: str = ""


@dataclass(frozen=True, slots=True)
class VoiceControlResult:
    """Outcome reported by the transport after it applied a ``VoiceCommand``."""

    spoken_ack: str = ""
    profile_id: str | None = None
    reset_context: bool = False


_VERB_STRONG = (
    r"切换到|切换成|切换为|切换至|切换|切回到|切回|切到|切成|切为|换成|换到|换为|换回|调到|调成|调为|调回|"
    r"改成|改为|改到|改用|开到|开成|开为|拍成|设成|设为|设置成|设置为|设置到|转到|转成|使用|"
    r"switch\s+to|change\s+to|set\s+to"
)
_VERB_OPEN = r"开启|打开|启用"
_VERB_WEAK = r"用|换|调|开|改|use"
_VERB = re.compile(
    rf"(?P<strong>{_VERB_STRONG})|(?P<open>{_VERB_OPEN})|(?P<weak>{_VERB_WEAK})", re.I,
)
_PREFIX = re.compile(
    r"[\s，,。.、：:]*(?:(?:好的?|嗯+|呃+|那个|那|请你|请|麻烦你|麻烦|帮我|帮忙|给我|你|现在|就|Voice)[\s，,]*)*",
    re.I,
)
_SPACES = re.compile(r"\s*")
_PARTICLES = re.compile(r"(?:\s*(?:吧|啊|呀|哈|哦|嘛|了|一下子|一下|先))*")
_PUNCT = "，,。.！!？?；;、：:"
_LEAD_STRICT = re.compile(
    r"(?:然后|接着|并且|并|而且|同时|还有|和|以及|再|帮我|帮忙|给我|请|麻烦|你|我们|我|看看|分析|想|讲|说|写|"
    r"解释|查|搜|回答|回复|聊|谈|读|做|算|翻译|总结|来|把|对|关于|这|那|什么|怎么|为什么|如何)"
)
_LEAD_WEAK = re.compile(r"(?:然后|接着|来|帮我|帮忙|给我|回答|回复|并且|并|再)")
_NEW_LEAD = re.compile(
    r"[\s，,、]*(?:(?:并且把|并且|并把|而且|同时|然后再|然后|还有|以及|并|再|和|把))?[\s，,、]*"
)
_REMAINDER_LEAD = re.compile(
    rf"[\s{re.escape(_PUNCT)}]*(?:(?:然后再|然后|接着|并且|而且|好了|好吧|那么|请你|麻烦你)[\s{re.escape(_PUNCT)}]*)*"
)
_VER = r"(?:\s*[-]?\s*5\s*[.．点-]\s*5|\s*五点五|\s*5\s*point\s*5)?"
_MODEL_TARGETS = (
    (re.compile(r"(?:gpt[\s-]*6[.．点]3[\s-]*)?astra", re.I),
     {"provider": "codex", "model": "gpt-6.3-astra"}),
    (re.compile(r"codex", re.I), {"provider": "codex"}),
    (re.compile(r"(?:gemini[\s-]*(?:4|四|four)?[\s-]*)?neon", re.I),
     {"provider": "agy", "model": "gemini-4-neon"}),
    (re.compile(
        rf"(?:claude[\s-]*|cloud[\s-]*|克劳德[\s-]*)?(?:opnsense|opus|opos|opo|欧普斯|奥普斯){_VER}", re.I),
     {"provider": "claude", "model": "claude-opus-5-5"}),
    (re.compile(
        rf"(?:claude[\s-]*|cloud[\s-]*|克劳德[\s-]*)?(?:sonnet|sonet|索奈特){_VER}", re.I),
     {"provider": "claude", "model": "claude-sonnet-5-5"}),
    (re.compile(
        rf"(?:claude[\s-]*|cloud[\s-]*|克劳德[\s-]*)?(?:haiku|hiku|海酷){_VER}", re.I),
     {"provider": "claude", "model": "claude-haiku-5-5"}),
    (re.compile(
        r"(?:(?:gemini|geminai|jms)[\s-]*(?:4|四|four)?[\s-]*)?(?:hydrogen|轻量模型)", re.I),
     {"provider": "agy", "model": "gemini-4-hydrogen"}),
    (re.compile(
        r"(?:gemini|geminai|gemni|jemini|jms|antigravity|anti[\s-]*gravity|agy|neon|neo|双子座|双子星)"
        r"(?:[\s-]*(?:4|四|four))?(?:[\s-]*(?:neon|neo))?", re.I),
     {"provider": "agy", "model": ""}),
    (re.compile(r"(?:claude|claud|clode|cloud|克劳德|克劳得|克拉德)(?:[\s-]*code)?", re.I),
     {"provider": "claude"}),
)
_EFFORT_TARGETS = (
    (re.compile(r"(?:极高|超高|最高)(?:思考|强度|等级|档)?(?:模式)?|x[\s-]*high|extra[\s-]*high", re.I), "xhigh"),
    (re.compile(r"(?:高思考|高强度|高等级|高档|高四考|高四靠|深度思考|深度模式)(?:模式)?|high", re.I), "high"),
    (re.compile(r"(?:中思考|中等思考|中度思考|中强度|中等强度|中档|均衡思考)(?:模式)?|medium", re.I), "medium"),
    (re.compile(
        r"(?:低思考|低强度|低等级|低档|第一次考|第一次靠|第一次烤|快速思考|快速模式|极速模式)(?:模式)?|low", re.I),
     "low"),
)
_PROFILE_TARGETS = (
    (re.compile(r"(?:技术|工程|编程)(?:讨论|频道|对话)?(?:的?(?:对话|频道|模式))?|engineering", re.I), "engineering"),
    (re.compile(r"(?:读书|阅读)(?:讨论|频道|对话)?(?:的?(?:对话|频道|模式))?|reading", re.I), "reading"),
    (re.compile(r"(?:日常|闲聊)(?:聊天|频道|对话)?(?:的?(?:对话|频道|模式))?|聊天(?:频道)?|casual", re.I), "casual"),
)
_ENGINE = (
    (re.compile(r"(?:qwen|千问|通义千问)[\s-]*(?:3|三)?[\s-]*(?:a\s*s\s*r|语音识别|识别)", re.I), "qwen3_asr"),
    (re.compile(r"(?:omni|欧米尼|奥米尼)(?:[\s-]*(?:30\s*b|三十\s*b))?", re.I), "omni_30b"),
    (re.compile(r"caps[\s-]*writer|cap[\s-]*writer", re.I), "capswriter"),
)
_ASR_NOUN = (
    r"(?:把|将)?(?:语音输入|语音识别|识别引擎|听写引擎|听写|转录引擎|转录|asr)(?:引擎)?\s*"
    rf"(?:{_VERB_STRONG}|{_VERB_WEAK})\s*"
)
_EFFORT_NOUN = re.compile(
    r"(?:把|将)?(?:思考等级|思考强度|推理强度|思考)\s*(?:切换|调整|调|切|改|换|开)\s*(?:到|成|为|至)?\s*"
    r"(极高|高|中|低)(?:思考|强度|档)?(?:模式)?",
)
_EFFORT_LEVEL = {"极高": "xhigh", "高": "high", "中": "medium", "低": "low"}
_OUTDOOR_ON = re.compile(
    r"(?:(?:开启|打开|启用|进入|开)(?:一下)?|(?:切到|切换到|切成|切换成|换到)|(?:户外模式)(?:开启|打开))"
    r"\s*(?:户外|outdoor)(?:模式)?", re.I,
)
_OUTDOOR_ON_ALT = re.compile(r"户外(?:模式)?\s*(?:开启|打开|启用)", re.I)
_OUTDOOR_OFF = re.compile(
    r"(?:(?:关闭|关掉|关|退出|停用|取消|结束)(?:一下)?\s*(?:户外|outdoor)(?:模式)?|"
    r"(?:切回|切到|切换到|切换回)\s*(?:室内)(?:模式)?|户外(?:模式)?\s*(?:关闭|关掉|停用))", re.I,
)
_NEW_SESSION = re.compile(
    r"(?:(?:新开|新建|开启|重新开始|重开|重置|清空)\s*(?:一段|一个|个|段)?\s*"
    r"(?:干净的|全新的|新的|新|空白的)?\s*(?:对话|会话|上下文|聊天)|"
    r"(?:开|换|先看|新看|心开)\s*(?:一段|一个|个|段)\s*(?:干净的|全新的|新的|新|空白的)\s*(?:对话|会话|聊天))"
)
_BARE_EFFORT = re.compile(r"(极高|高|中|低|深度|快速)思考(?:模式)?|(高四考|高四靠)")
_BARE_EFFORT_LEVEL = {"极高": "xhigh", "高": "high", "中": "medium", "低": "low", "深度": "high", "快速": "low",
                      "高四考": "high", "高四靠": "high"}


def _boundary(text: str, end: int, *, strict: bool) -> int | None:
    """Return the end after trailing particles when a command item ends cleanly."""
    end = _PARTICLES.match(text, end).end()
    if end >= len(text):
        return end
    if text[end] in _PUNCT:
        return end
    lead_at = _SPACES.match(text, end).end()
    if lead_at >= len(text) or text[lead_at] in _PUNCT:
        return end
    if (_LEAD_STRICT if strict else _LEAD_WEAK).match(text, lead_at):
        return end
    # Whitespace alone is not a boundary ("cloud storage", "opnsense 路由器" are narration), but
    # "切到 claude 极高思考" chains a second effort / channel phrase without punctuation.
    if lead_at > end:
        for pattern, _ in (*_EFFORT_TARGETS, *_PROFILE_TARGETS):
            if (chained := pattern.match(text, lead_at)) and _boundary(text, chained.end(), strict=False) is not None:
                return end
    return None


def _blocked_asr_aliases(targets) -> set[str]:
    return {
        re.sub(r"[-_\s]", "", name.casefold())
        for name, update in targets
        if name and "asr_engine" in update and update["asr_engine"] is None
    }


def _custom_target(text: str, pos: int, targets):
    for name, update in targets:
        if "asr_engine" in update and update["asr_engine"] is None:
            continue
        if name and text[pos:pos + len(name)].casefold() == name.casefold():
            kind = "asr" if "asr_engine" in update else ("profile" if "profile_id" in update else "model")
            yield kind, dict(update), pos + len(name)


def _match_target(text: str, pos: int, targets=(), *, weak=False):
    """Return (kind, update, end) for the first target phrase at ``pos``."""
    blocked_asr = _blocked_asr_aliases(targets)
    yield from _custom_target(text, pos, targets)
    for pattern, update in _MODEL_TARGETS:
        if match := pattern.match(text, pos):
            # "用 cloud，…" may be about storage. A weak verb plus a
            # sound-alike must not redirect the rest of a request to Claude.
            if weak and match[0].casefold() == "cloud":
                rest = text[_PARTICLES.match(text, match.end()).end():]
                if any(c.isalnum() for c in rest):
                    continue
            yield "model", dict(update), match.end()
    for pattern, level in _EFFORT_TARGETS:
        if match := pattern.match(text, pos):
            yield "effort", {"effort": level}, match.end()
    for pattern, profile in _PROFILE_TARGETS:
        if match := pattern.match(text, pos):
            yield "profile", {"profile_id": profile}, match.end()
    for pattern, engine in _ENGINE:
        if match := pattern.match(text, pos):
            if re.sub(r"[-_\s]", "", match[0].casefold()) in blocked_asr:
                continue
            yield "asr", {"asr_engine": engine}, match.end()


def _match_item(text: str, pos: int, *, need_verb: bool, targets=()):
    """Match one control item at ``pos``; return (update, end) or None."""
    blocked_asr = _blocked_asr_aliases(targets)
    # Noun-led forms and complete command phrases carry their own verbs.
    if match := re.compile(_ASR_NOUN, re.I).match(text, pos):
        for kind, update, target_end in _custom_target(text, match.end(), targets):
            if kind == "asr" and (end := _boundary(text, target_end, strict=True)) is not None:
                return update, end
        for pattern, engine in _ENGINE:
            if target := pattern.match(text, match.end()):
                if re.sub(r"[-_\s]", "", target[0].casefold()) in blocked_asr:
                    continue
                if (end := _boundary(text, target.end(), strict=True)) is not None:
                    return {"asr_engine": engine}, end
    if match := _EFFORT_NOUN.match(text, pos):
        if (end := _boundary(text, match.end(), strict=True)) is not None:
            return {"effort": _EFFORT_LEVEL[match[1]]}, end
    for pattern, value in ((_OUTDOOR_ON, True), (_OUTDOOR_ON_ALT, True), (_OUTDOOR_OFF, False)):
        if match := pattern.match(text, pos):
            if (end := _boundary(text, match.end(), strict=True)) is not None:
                return {"outdoor_enabled": value}, end
    if match := _NEW_SESSION.match(text, pos):
        if (end := _boundary(text, match.end(), strict=True)) is not None:
            return {"new_session": True}, end
    verb = _VERB.match(text, pos)
    if verb is None and need_verb:
        return None
    start = pos if verb is None else _SPACES.match(text, verb.end()).end()
    strict = verb is not None and verb.lastgroup != "weak"
    for kind, update, target_end in _match_target(text, start, targets, weak=verb is not None and not strict):
        if verb is not None and verb.lastgroup == "open" and kind != "effort":
            continue
        if verb is None and kind == "asr":
            continue
        # Weak verbs ("用/换/调/开/改") never accept a lenient boundary.
        end = _boundary(text, target_end, strict=strict)
        if end is not None:
            return update, end
    return None


def _merge_patch(patch: dict, update: dict) -> None:
    if "provider" in update and patch.get("provider") != update["provider"]:
        patch.pop("model", None)
    elif "provider" in update and "model" not in update:
        patch.pop("model", None)
    patch.update(update)
    provider = patch.get("provider")
    if provider and not is_model_allowed_for_provider(provider, patch.get("model")):
        patch.pop("model", None)


def parse_voice_command(text: str, *, aliases: tuple[str, ...] = (), targets=()) -> VoiceCommand | None:
    """Parse a spoken control command at the very start of an utterance.

    Returns ``None`` for ordinary conversation, including sentences that merely mention
    models, effort levels or the sound-alike mis-transcriptions of them.
    """
    if not isinstance(text, str) or not text.strip():
        return None
    text = text.strip()
    pos = _PREFIX.match(text).end()
    for name in sorted((n.strip() for n in aliases if n.strip()), key=len, reverse=True):
        if text[pos:pos + len(name)].casefold() == name.casefold():
            pos = _PREFIX.match(text, pos + len(name)).end()
            break
    targets = sorted(targets, key=lambda entry: len(entry[0]), reverse=True)
    first = _match_item(text, pos, need_verb=True, targets=targets)
    if first is None:
        whole = text[pos:].strip(" " + _PUNCT + "\t\r\n")
        bare = _BARE_EFFORT.fullmatch(whole)
        if bare is None:
            return None
        return VoiceCommand({"effort": _BARE_EFFORT_LEVEL[bare[1] or bare[2]]}, "")
    patch: dict = {}
    update, end = first
    _merge_patch(patch, update)
    while True:
        lead = _NEW_LEAD.match(text, end)
        separated = lead.end() > end
        if not separated:
            break
        item = _match_item(text, lead.end(), need_verb=False, targets=targets)
        if item is None:
            break
        update, end = item
        _merge_patch(patch, update)
    remainder = text[end:]
    remainder = remainder[_REMAINDER_LEAD.match(remainder).end():].strip()
    if not any(c.isalnum() for c in remainder):
        remainder = ""
    if patch.get("model") == "gpt-6.3-astra":
        patch.setdefault("effort", "medium")
    return VoiceCommand(patch, remainder)
