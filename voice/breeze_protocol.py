"""Breeze TTS 2 native delivery protocol, presets, cue rules and Skill location."""
from __future__ import annotations

from pathlib import Path
import re

from .tts_skill import CueReaction, TTSProtocol

BREEZE_CHAT_DELIVERY = "像在跟熟人当面聊天，顺着意思自然连读，重点轻轻带出来，问句和转折有起伏。"

BREEZE_CHAT_TONES: dict[str, str] = {
    "自然": BREEZE_CHAT_DELIVERY,
    "忍笑": BREEZE_CHAT_DELIVERY + "说话时忍着笑，后半句才透出一点笑意。",
    "无奈释然": BREEZE_CHAT_DELIVERY + "开头有点无奈，转折后慢慢放松，轻声收尾。",
    "低落": BREEZE_CHAT_DELIVERY + "这段略带失落，语速稍缓，句尾自然收住。",
    "轻快": BREEZE_CHAT_DELIVERY + "这段带点笑意，节奏轻快一点。",
    "无奈": BREEZE_CHAT_DELIVERY + "这段带点无奈，转折处稍放慢。",
    "认真": BREEZE_CHAT_DELIVERY + "这段语气认真，稍稍强调关键词。",
    "释然": BREEZE_CHAT_DELIVERY + "这段语气放松下来，句尾带点释然。",
}

BREEZE_INFLECTION_PATTERN = r"[\u3400-\u9fff，、]{1,36}"
BREEZE_CUE_PATTERN = (
    r"\[(?:笑|叹气|咳嗽|清嗓子)\]"
    r"|\((?:laugh|chuckle|giggle|sigh|cough|clears throat|whispering|gasp)[^)]*\)"
)
BREEZE_PAREN_PREFIXES = ("laugh", "chuckle", "giggle", "sigh", "cough", "clears throat", "whispering", "gasp")

# Breeze receives the two tested Chinese tags, never the Voice-only aliases.
BREEZE_CHINESE_REACTIONS: dict[str, CueReaction] = {
    "[笑]": CueReaction("[笑]", compact=True),
    "[调侃笑]": CueReaction("[笑]", compact=True, seed=43),
    "[叹气]": CueReaction("[叹气]", compact=False),
    "[短叹]": CueReaction("[叹气]", compact=False),
    "[长叹]": CueReaction("[叹气]", compact=True, seed=43, pace_long_sigh=True),
}

BREEZE_COMPACT_PROMPT = (
    "[本轮以此 Voice 流式协议为准：默认自然聊天，靠措辞和标点表达起伏。明显转折时可在整句前偶尔加 "
    f"<!-- tone: 低落 -->（一句）或 <!-- tone: 低落 2 -->（连续两句），可选{'、'.join(BREEZE_CHAT_TONES)}，"
    "随后自动回到聊天语气。也可写 <!-- tone: 自然 2 | 前半句故作认真，后半句才露出笑意 -->，"
    "竖线后只描述这段怎么说（最多36个汉字或中文逗号、顿号），保持原声线。"
    "含笑说话或略感无奈用语气表达。想真的发出声音，在发生处写隐形注释："
    "友善地笑用 <!-- cue: [笑] -->，带点玩味、轻微揶揄才用 <!-- cue: [调侃笑] -->，"
    "快速叹一声用 <!-- cue: [叹气] -->，吸气后长叹用 <!-- cue: [长叹] -->。"
    "两句短话之间有这些声音时，提前在第一句前写 <!-- tone: 自然 2 --> 让两句连读。"
    "朗读原文时保持原文。合成听感以用户反馈为准。]"
)

BREEZE_SKILL_PATH = Path(__file__).resolve().parent / "skills" / "breeze" / "SKILL.md"

BREEZE_PROTOCOL = TTSProtocol(
    engine="breeze",
    label="Breeze TTS 2",
    direction_mode="presets",
    default_direction=BREEZE_CHAT_DELIVERY,
    tone_presets=tuple(BREEZE_CHAT_TONES.items()),
    tone_inflection_pattern=BREEZE_INFLECTION_PATTERN,
    max_tone_sentences=2,
    allow_consecutive_tones=False,
    cues=tuple(BREEZE_CHINESE_REACTIONS),
    cue_pattern=BREEZE_CUE_PATTERN,
    cue_modifiers=("(whispering",),
    inline_cues=True,
    inline_paren_prefixes=BREEZE_PAREN_PREFIXES,
    max_piece_weight=600,
    compact_prompt=BREEZE_COMPACT_PROMPT,
    cue_reactions=tuple(BREEZE_CHINESE_REACTIONS.items()),
    before_sigh_ellipsis=True,
    tight_leading_cue=r"^\[叹气\] +(?=[\u3400-\u9fff])=>[叹气]",
    paired_cues=tuple(BREEZE_CHINESE_REACTIONS),
)


def breeze_delivery_label(direction: str | None) -> str | None:
    """Recognize only the bounded Breeze instructions accepted by the Breeze speech parser."""
    if direction == BREEZE_CHAT_DELIVERY:
        return "default"
    for name, base in BREEZE_CHAT_TONES.items():
        if direction == base:
            return name
    for name, base in BREEZE_CHAT_TONES.items():
        if direction and direction.startswith(base) and re.fullmatch(
            BREEZE_INFLECTION_PATTERN + "。", direction[len(base):]
        ):
            return name + "+细节"
    return None
