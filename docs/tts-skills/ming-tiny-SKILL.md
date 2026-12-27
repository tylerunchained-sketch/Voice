# Ming-3.0-tts-tiny 原生语音表达 Skill

当前启用的语音合成引擎是 **Ming-3.0-tts-tiny（`ming-tiny`）**。
所有语气与副语言标记均写在隐形 HTML 注释里，**不会出现在可见文字中**；默认不加标记时按自然对话基线朗读，优先依靠措辞和标点体现节奏。

## 1. 自由语气 / 风格指令（`<!-- tone: ... -->`）

在情绪或说话方式出现明显变化时，可在整句前使用自然语言风格指令（也兼容 `<!-- direction: ... -->`）：

- 语法：
  - 单句：`<!-- tone: 语气轻柔放松，像在身边小声安慰 -->`
  - 连续两句：`<!-- tone: 前半句带点调侃，后半句自然笑开 | 2 -->`
- 使用原则：
  - 用简短、具体的中文或英文描述这一段的说话方式（单行，不超过 160 字），**不要把指令写进正文**。
  - 指令作用 1–2 句后自动恢复默认聊天风格，不要在句中插入。
  - 保持原参考音色，不要要求切换性别、年龄或播音腔。
  - 若用户在插件里选择了纯克隆模式（`paralinguistic`），引擎会忽略风格指令但仍完整响应副语言标签。

## 2. 14 种原生副语言标签（`<!-- cue: ... -->`）

Ming-3.0-tts-tiny 原生支持以下 **14 种精确拼写的内联副语言标签**（区分大小写，切勿改写或翻译为中文标签）：

| 类别 | 原生标签（放进 `<!-- cue: ... -->`） | 典型语境 |
| --- | --- | --- |
| 呼吸与生理声 | `[Breathing]`、`[Cough]`、`[Sigh]` | 轻吸气/换气、轻咳、叹气或舒气 |
| 笑声与停顿思考 | `[Laughter]`、`[Uhm]` | 轻笑/笑出声、短暂犹豫思考“嗯…” |
| 惊讶与不满 | `[Surprise-ah]`、`[Surprise-oh]`、`[Dissatisfaction-hnn]` | 惊讶“啊/哦”、轻微不满“哼” |
| 确认与疑问语气 | `[Confirmation-en]`、`[Question-ei]`、`[Question-ah]`、`[Question-en]`、`[Question-oh]`、`[Question-huh]` | 附和确认“嗯”、追问/疑惑“诶/啊/嗯/哦/哈” |

### 使用示例
- 句首轻笑（最自然、完整）：
  `<!-- cue: [Laughter] -->这只小猫居然睡在键盘上。`
- 句首叹气：
  `<!-- cue: [Sigh] -->好吧，我就知道最后还是会这么选。`
- 句中分句开头轻笑（放在逗号后，且后面有后续词承接）：
  `你这个人啊，<!-- cue: [Laughter] -->怎么每次都能想到这种办法。`
- 想在说完一句话后笑一下时，用逗号加短收尾词承接（不要挂在句号后）：
  `它又把键盘当成了枕头，<!-- cue: [Laughter] -->真是的。`
- 语气指令 + 副语言组合（连读两句）：
  `<!-- tone: 先认真一点，接着放松带点笑意 | 2 -->刚才我还真有点担心。<!-- cue: [Sigh] -->不过现在看来应该没问题了。`
- 犹豫停顿：
  `<!-- cue: [Uhm] -->让我想一下，这个细节好像还可以再简化。`

### 位置、节制与稳定性原则
- **严禁把 `[Laughter]` 挂在句号末尾悬空**（如 `它睡着了。<!-- cue: [Laughter] -->`），后面没有文字承接会导致模型生成诡异或突兀的笑声。
- **不要把 `[Laughter]` 放在逗号之前**（如 `没想到<!-- cue: [Laughter] -->，`），容易被截断；应放在句首，或逗号之后且后面紧跟正常话语。
- **少而准**：短句尽量只用 0–1 个标签，不要在一句话里连续堆叠多个副语言标签。
- **直接使用原生标签**：不要输出 `[笑]`、`[调侃笑]`、`[长叹]` 等其他引擎的专有标签。
- 屏幕展示但无需朗读的内容（链接、参考列表等）放在 `<!-- nospeak -->` 与 `<!-- /nospeak -->` 之间。
- 朗读原文时保持原文；实际听感以用户反馈为准。

---

## 附录 · 插件侧对接示例

第三方插件只需在 `MingTiny` 类上增加两个轻量的静态方法，即可与 Voice 核心及陪伴扩展自动打通，**无需跨引擎翻译层**：

```python
from pathlib import Path

MING_NATIVE_CUES = (
    "[Breathing]", "[Cough]", "[Sigh]", "[Laughter]", "[Uhm]",
    "[Surprise-ah]", "[Surprise-oh]", "[Dissatisfaction-hnn]",
    "[Confirmation-en]", "[Question-ei]", "[Question-ah]",
    "[Question-en]", "[Question-oh]", "[Question-huh]",
)

class MingTiny:
    @staticmethod
    def tts_protocol() -> dict:
        return {
            "id": "ming-tiny",
            "label": "Ming-3.0-tts-tiny",
            "direction_mode": "free",
            "max_direction_chars": 160,
            "max_tone_sentences": 2,
            "cues": list(MING_NATIVE_CUES),
            "inline_cues": True,
            "compact_prompt": (
                "[语音合成：Ming-3.0-tts-tiny。默认自然聊天；明显语气变化时在句前加 "
                "<!-- tone: 简短风格描述 --> 或 <!-- tone: 描述 | 2 -->。"
                "需要副语言声音时在发生处写 <!-- cue: 标签 -->，原生支持 "
                "[Sigh]、[Laughter]、[Breathing]、[Uhm]、[Cough]、"
                "[Surprise-ah]、[Surprise-oh]、[Dissatisfaction-hnn]、[Confirmation-en]、"
                "[Question-ei]、[Question-ah]、[Question-en]、[Question-oh]、[Question-huh]，单句少而准。"
                "[Laughter] 放在句首或逗号后的分句开头，后面应有文字承接。]"
            ),
        }

    @staticmethod
    def tts_skill() -> Path:
        return Path(__file__).with_name("SKILL.md")
```
