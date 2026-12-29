# 给 Voice 添加插件

把 Python 包安装到运行 Voice 的环境，重新打开面板，在「设置」中选择相应的引擎或渠道。新插件通过入口点注册，无需修改 Voice 的代码或模型列表。插件和本机程序一样以当前用户权限运行，请选择可信来源。

## 先运行一个完整示例

示例中两个文字插件不需要账号、设备或模型。使用 [Windows 便携版](packaging.md) 时，打开 `Plugins.exe`，选择「插件文件夹…」并指向 `examples/voice_demo`，也可以通过「Wheel 文件…」选择已构建的本地包。安装后完全退出 Voice（包括托盘）再重新打开。更新时重新安装同名包，移除时在插件管理器里选中包并点击「卸载」。

从源码运行时，在仓库根目录使用 PowerShell。

```powershell
$py = ".\.venv\Scripts\python.exe"
& $py -m pip install .\examples\voice_demo
& $py -B .\tools\check_plugin.py agent demo-count --text "Voice 123"
& $py -B .\tools\check_plugin.py channel demo-loopback
```

在「设置」里把对话引擎设为 `demo-count`，渠道设为 `demo-loopback`，把渠道的示例文字设为 `Voice 123`。进入「对话」并连接渠道。计数器会分两块回复「共 8 个字符。其中有 3 个数字。」渠道只在内存中接收一次完整回复，断开即清空。可以取消选择 Agent，单独测试接收。

同一包还包含能在 CPU 上运行的 Zipformer 英文识别和 Piper 英文合成。试听英文合成时，请在配置里把试听文字改为 `Hello. This is a preview of Voice.` 等英文内容，再点「试听并保存」。见[模型准备与离线验证](../examples/voice_demo/README.md)及[实现源码](../examples/voice_demo/voice_demo.py)。另有独立的 [Vosk 识别包](../examples/vosk/voice_vosk.py)。

## 注册自己的包

在独立 Python 项目的 `pyproject.toml` 中填写要提供的组。下面的模块名和类名应替换为自己的实现。可以只声明其中一项。

```toml
[project.entry-points."voice.v1.asr"]
acme-recognizer = "acme_voice:Recognizer"

[project.entry-points."voice.v1.tts"]
acme-speaker = "acme_voice:Speaker"

[project.entry-points."voice.v1.agent"]
acme-assistant = "acme_voice:Assistant"

[project.entry-points."voice.v1.channel"]
acme-inbox = "acme_voice:Inbox"
```

每个入口点指向无参数工厂或可无参实例化的类。入口点名称会显示在面板中，也用于关联已存设置。同组内名称须唯一，避开 [内置引擎名称](../voice/plugins.py)。重名时 Voice 会提示冲突。

| 组 | 可实现的方法，按调用优先级排列 |
| --- | --- |
| `voice.v1.asr` | `transcribe_chunk(pcm, context)` 或 `transcribe(wav)` |
| `voice.v1.tts` | `stream_turn(turn, first, rest, *, direction=None)`、`stream_pcm(piece)` 或 `synthesize(text, *, volume, rate)` |
| `voice.v1.agent` | `stream_turn(turn, user_input, *, prompt=None)`、`stream_reply(text)` 或 `reply(text)` |
| `voice.v1.channel` | 单次投递用 `deliver(text)`，连接用 `events()`，连接期间的回传用 `send_event(event)` 或文字投递 |

同步方法适合阻塞式 SDK。除工厂和 `fields()` 外，普通单次调用也可写成协程。流式方法和 `events()` 应直接返回可 `aclose()` 的异步迭代器。最简单的写法是在 `async def` 中使用 `yield`。不要先返回一个需要等待的协程，再从协程返回迭代器。

## 设置与生命周期

发现插件时仅读取已安装包的元数据。打开设置时，独立进程会创建实例并调用可选的同步 `fields()`。构造函数、模块导入和 `fields()` 都应保持轻量，不启动模型、登录、连接渠道或占用音频设备。

```python
class Speaker:
    @staticmethod
    def fields():
        return [
            dict(key="model", label="模型目录", type="directory"),
            dict(key="voice", label="音色", type="choice",
                 choices=[("默认", 0), ("第二位", 1)], default=0),
        ]

    def configure(self, options):
        self.folder = options.get("model")
        if not self.folder:
            raise ValueError("请在设置中选择模型目录")
        self.voice = int(options.get("voice", 0))

    def start(self):
        from acme_sdk import LocalSpeaker  # 替换为自己的 SDK
        self.model = LocalSpeaker(self.folder)

    def synthesize(self, text, *, volume, rate):
        return self.model.render_wav(text, voice=self.voice, volume=volume, rate=rate)

    def close(self):
        if getattr(self, "model", None) is not None:
            self.model.close()
            self.model = None
```

- `fields()` 返回能被 JSON 序列化的字段列表。每项有唯一的 `key`，可带 `label`、`default`、`hint`。`string` 为默认单行文字，可设 `placeholder`。`text` 为多行文字。`file`、`directory` 带浏览按钮。`bool` 是复选框。`int` 和 `float` 支持 `min`、`max`，浮点还可设 `step`、`decimals`。`choice` 的 `choices` 为「显示名、实际值」对。
- 长表单可在一组的首个字段上添加 `section`，如 `section="调音"`，之后的字段归入同组。使用 `VoiceCtl.exe schema` 可以读取相同定义。路径可声明 `absolute=True`。多行选项用 `allowed_lines` 列出允许的值。
- 工作进程按需创建新实例，依次调用可选的 `configure(options)` 与 `start()`。第一次使用时配置可能为空，插件自身应处理默认值、检查必填项，并在错误中说明如何修复。设置保存在本机，凭据宜通过独立的凭据管理方式读取。避免把密钥、录音或对话写进设置、日志或异常。
- 名称和配置不变时会复用已启动的实例。桌面和渠道可共享相同配置的识别或合成模型。切换、面板卸载或退出时，最后一个使用方释放后调用可选的 `close()`。配置或启动失败也可能调用它，清理代码要能处理尚未初始化的资源。
- 支持原地释放和重载的 ASR / TTS 插件可声明 `supports_idle_release = True`。宿主会在配置的「资源」中添加 `idle_minutes`，请不要在 `fields()` 中重复声明。默认 0 保持加载。启用后，一次识别或完整的流式合成结束且没有其他使用方正在调用时才会开始计时。超时后调用 `close()`，下次使用会在**同一实例**上依次重新执行 `configure(options)`、`start()`。插件应能在关闭期间读取协议和 Skill，恢复时重建旧会话资源。对于 `external=True` 的已有服务，宿主不安排定时释放。未声明时保持既有生命周期。
- 工作进程会把阻塞式单次调用放到工作线程。若底层库需要线程初始化，请在使用它的线程内完成。取消时同步调用可能仍需等 SDK 返回。异步流应在 `finally` 中清理资源，继续传播取消，避免向下一回合发送迟到结果。
- 需要管理子进程的 ASR 或 TTS 插件可提供无参数 `is_running()`。复用已加载的实例前，Voice 会调用它。返回假值或抛出异常时会放弃该实例，下一次正常加载可重新启动。这个检查应快速返回，不启动服务、不读取用户内容。没有该方法时仍按名称和参数复用。
- 合成插件的 `close()` 应能安全重试。上次关闭抛出异常时，Voice 不再向该实例投递合成请求。用户再次请求释放时，Voice 会重试清理，确认成功前不会将空的引擎列表当作资源已经释放。
- 音频设备和播放队列由 Voice 管理。识别、合成插件只处理输入与输出数据。诊断信息写标准错误流，标准输出留给工作进程通信。

## 语音识别

整段接口 `transcribe(wav)` 接收完整的 16 位单声道或双声道 PCM WAV 字节，返回文本。文件输入保留原采样率和声道，插件按需转换。录音路径会把采集到的语音片段封装成 16 kHz 单声道 WAV。

分段接口 `transcribe_chunk(pcm, context)` 接收 16 kHz 单声道有符号 16 位小端 PCM 字节，没有 WAV 头。`context` 为前文提示，可为空。只返回**本段新增**的 `[(语气提示, 文字), ...]`，没有提示用空字符串，无人声可返回空列表。识别器可在每次调用中使用独立解码流，避免会话之间串入旧内容。

长音频按停顿切段，默认单段上限约 25 秒（可在 `asr_protocol()` 中按引擎能力声明 `chunk_seconds`）。分段接口下 Voice 负责将文件转为目标格式、拼接已完成片段并保留错误前的文字。如当前段内有可靠的部分结果，可在异常的 `partial_segments` 属性中提供相同格式的列表。详见 [capture.py](../voice/capture.py)。

### 声明识别能力协议与 ASR Skill（可选）

如果 ASR 引擎有特定输出特性（例如输出情绪/语气/副语言标注、使用自定义标签格式、指定分块时长或口语切换别名），可按需实现两个轻量的同步方法，让 Voice 动态向对话模型说明当前 ASR 的输入特征，而无需在 Voice 核心或静态提示词里写死任何模型规则。没有这两个方法时，Voice 仍可调用原有的识别接口。

- `asr_protocol()`：同步返回 JSON 可序列化字典（或 `voice.asr_skill.ASRProtocol`），可声明：
  - `produces_cues`（`bool`，默认 `False`）：是否会输出语气、情绪或副语言标注。
  - `cue_format`（可选）：面向模型说明的标注格式描述，例如 `"[简短中文语气/副语言标签]"` 或 `"<|EMOTION|>"`。
  - `cue_template`（可选，默认 `"[{cue}] "`）：向模型拼接非空标注时的格式模板，必须包含 `{cue}`。
  - `cue_pattern`（可选）：用于切分上下文提示时剥离旧标注的正则表达式。
  - `neutral_cues`（可选）：该引擎自身需要过滤的中性语气词列表。
  - `chunk_seconds`（可选，默认 `25`，范围 `4–120`）：长语音分段上限秒数。
  - `aliases`（可选）：口语切换该引擎的称呼别名列表。
  - `context_note`（可选）：2–4 行面向对话模型的客观说明（例如说明标注由识别模型判断、非用户手打，或说明纯文本转译不含语气标签）。
- `asr_skill()`：同步返回随包附带的 `SKILL.md` 路径（`Path`）或 UTF-8 Markdown 字符串（上限 64 KiB），或返回 `None`。未显式实现 `asr_skill()` 的第三方 ASR 插件包，若在模块同级目录提供 `SKILL.md`，Voice 也会自动发现。

Voice 按真实对话会话身份（频道、陪伴会话标识与对话引擎后端）跟踪当前运行期内已告知模型的 ASR 状态：仅在**首次语音输入**、**会话内切换 ASR**、**新开对话 / 扩展重建 / 上下文压缩后**注入一次当前 ASR 的上下文说明（进程重启恢复既有会话时也会在首轮语音重新校准一次），同会话同 ASR 后续连续语音不再逐轮重复。在陪伴扩展等具备工具调用能力的会话中，还支持通过 `recall_context(topic='识别：{"action":"skill"}')` 按需读取该回合实际识别引擎的完整协议与 Skill（支持 `known` 同版去重；若本轮刚通过语音指令切换了 ASR，同时附带 `next_engine` 提示下一轮引擎）。`VoiceCtl asr-skill` 与 `tools/check_plugin.py asr <名称>` 会一并查询和校验 `asr_protocol()` 与 `asr_skill()`。

## 语音合成

要给尚未适配的 TTS 制作可离线安装的独立 wheel，请先看[从官方接口制作独立 TTS 插件](tts-plugin.md)。便携版的 `VoiceCtl.exe tts-plugin` 可以直接生成本机 HTTP 适配器，也可以打入你编写的 SDK 适配器。它会同步生成 `tts_protocol()`、`SKILL.md` 和 `compact_prompt`。[Kokoro 基础朗读映射](tts-kokoro.json)可直接用于 check 和 build。安装后用 `setup 组名 --verify-only --expression "带注释的短句"` 比较可见文字与朗读内容。

- **完整 WAV**。`synthesize(text, *, volume, rate)` 接收纯文本，音量范围 0–100，相对语速 −10 至 10，返回完整的 16 位单声道或双声道 PCM WAV 字节。实时播放路径按分句请求原速、标准音量，再由主程序统一转换采样率、调整速度和播放音量。这个接口无法接收独立的语气参数。声明预设或自由语气时，请实现 `stream_pcm` 或 `stream_turn`，否则插件检查和带语气的试读会报错。
- **逐包 PCM**。`stream_pcm(piece)` 对每个 `SpeechPiece` 逐包产出 24 kHz 单声道有符号 16 位小端 PCM `bytes`。每包字节数必须是偶数，每个分句要有音频。`piece.text` 是要朗读的文字。网络分包和分句彼此独立，避免在每包末尾加停顿。
- **整回合流**。`stream_turn(turn, first, rest, *, direction=None)` 先处理 `first`，随后用 `async for` 读取 `rest`。按每句 `SPEAKING`、一个或多个 `PCM`、`PIECE_DONE` 的顺序产出 `StreamEvent`，整轮以一次 `TTS_DONE` 结束。使用 `StreamEvent.for_turn(turn, EventKind.SPEAKING, piece=piece)` 等方法保留主程序传来的回合与播放编号。PCM 格式同上。需要主动停止底层请求时实现 `cancel_and_retire(gen_id)`，按收到的播放编号取消，返回是否已处理。

下面是逐包接口的最小结构。`self.model` 由插件在 `start()` 中创建，SDK 应提供指定格式的异步音频流。

```python
async def stream_pcm(self, piece):
    async for packet in self.model.stream(piece.text, sample_rate=24000):
        yield packet
```

参考 [事件类型](../voice/models.py)、[适配与取消](../voice/engines.py)及 [Breeze 整回合实现](../voice/breeze.py)。

### 声明原生表达协议与 TTS Skill（可选）

如果 TTS 引擎原生支持语气指令（`SpeechPiece.direction`）或内联副语言标签（如 `[Sigh]`、`[Laughter]`），可按需实现两个轻量的同步方法，让对话模型直接输出该引擎的原生表达，无需跨引擎翻译层。没有这两个方法时，Voice 默认按纯文本引擎处理。

- `tts_protocol()`：同步返回 JSON 可序列化字典（或 `voice.tts_skill.TTSProtocol`），声明：
  - `direction_mode`：`"none"`（纯文本）、`"presets"`（预设档位，如 Breeze）或 `"free"`（自由自然语言指令，如 Ming）。自由模式下，模型写的 `<!-- tone: 风格描述 -->`、`<!-- tone: 风格描述 | 2 -->` 或 `<!-- direction: 风格描述 -->` 会从可见文字中剥离并原样透传到 `SpeechPiece.direction`。
  - `cues`：引擎原生副语言标签列表（如 `["[Sigh]", "[Laughter]", "[Breathing]", "[Uhm]"]`）。模型在发生处写 `<!-- cue: [Sigh] -->`，可见文字保持干净，朗读文本直接携带对应原生标签。
  - `cue_modifiers`（可选）：仅改发声方式而不占独立停顿时间的标签前缀，供句间停顿计算排除。
  - `inline_cues`（可选，默认 `False`）：是否同时识别正文中的裸标签。
  - `max_direction_chars`（可选，默认 `160`）、`max_tone_sentences`（可选，默认 `2`）、`compact_prompt`（可选，供无工具会话使用的精简提示）。
- `tts_skill()`：同步返回随包附带的 `SKILL.md` 路径（`Path`）或 UTF-8 Markdown 字符串（上限 64 KiB），或返回 `None`。未显式实现 `tts_skill()` 的第三方插件包，若在模块同级目录提供 `SKILL.md`，Voice 也会自动发现。

### 给自己的 TTS 配一份 Skill

**协议告诉 Voice 能传什么，Skill 告诉 Agent 什么时候用、怎么写。** 语音模型、插件和表达规则可以分别提供。用户可在「设置 → 语音合成 → 表达规则（TTS Skill）」[导入或恢复规则](settings.md#表达规则tts-skill)。自定义内容只覆盖当前配置中该引擎的表达指引，不会修改协议，也不会从模型权重猜测标签。

**先查现有插件。** 在便携版目录运行 `.\VoiceCtl.exe tts-skill`。如果已经返回 `skill`，直接用这份说明。如果插件只有协议，先看 `protocol` 和 `fallback`。纯文本朗读无需额外文件。

**如果你维护插件，或想让 Agent 帮你适配**，可以把下面这段话连同引擎的官方文档和插件源码交给它。

> 请按这个引擎当前版本和模式的文档，检查插件能否把语气指令传给模型、原生标签能否发声。把已支持的能力写入 `tts_protocol()`，为对话模型写一份中文 `SKILL.md` 和一段 `compact_prompt`。写清何时用自然文本、每个标签的准确拼写和位置、语气作用几句、哪些模式会忽略指令。每种能力给一个最短例子。没有依据的功能请留空。把规则打进插件，检查安装后的查询结果，给我一组能对比试听的句子。

1. **核对传参。** `stream_pcm(piece)` 或 `stream_turn(...)` 需要把 `piece.direction` 交给模型对应的风格参数，并正确处理 `piece.text` 中的原生标签。只实现 `synthesize(text, *, volume, rate)` 的插件收不到单独的方向参数。只增加 Markdown 不会让模型多出一种能力。
2. **随插件分发。** 对第三方插件，若没有实现 `tts_skill()`，把文件放在定义引擎类的 Python 模块旁，或该目录的 `skills/引擎入口名/SKILL.md`。把它列入打包工具的资源清单并检查 wheel 里确实有该文件。若已实现 `tts_skill()`，以返回值为准，返回 `None` 会跳过自动发现。可参考 [Ming 的完整示例](tts-skills/ming-tiny-SKILL.md)。
3. **验证安装结果。** 在便携版中安装可信的新版插件，完全退出并重开 Voice。把下面的 `my-tts` 替换成真实入口名。核对协议与正文，再用相同音色和句子分别试听普通文本、单个语气指令、单个副语言标签。检查可见回复是否干净，下一句能否恢复自然读法。

```powershell
.\runtime\python.exe -B .\tools\check_plugin.py tts my-tts
.\VoiceCtl.exe tts-skill my-tts
```

**对话模型如何拿到规则**

- 在 Voice 发起的可播报对话中，普通会话直接附上自定义规则全文和当前协议限制。长文会占用更多上下文，建议写短。未自定义时优先使用插件的 `compact_prompt`，没有这段提示时内联不超过 2,400 个字符的插件 Skill，或按协议生成简短用法。更新标签时记得同步修改精简提示。
- 陪伴会话在支持动态工具且提供 `recall_context` 时，可收到当前引擎的索引和 Skill 版本，按需调用 `recall_context(topic='语音：{"action":"skill"}')` 取全文。换引擎后按当前版本重新核对。
- 外部 Agent 独立生成的回复，例如 T3 项目自动朗读，生成时不经过上述提示流程。请让那个 Agent 在生成可朗读的回复前运行 `VoiceCtl.exe tts-skill`，或把相应规则加入它自己的项目指令。只想朗读原文时无需加标签。

## 对话引擎

`reply(text)` 返回完整非空文本。`stream_reply(text)` 按顺序产出新增文本片段，避免重复发送已生成的前缀。两种方法收到的文字可能包含 Voice 组合的提示词。

需要区分用户原话和完整提示时，使用 `stream_turn(turn, user_input, *, prompt=None)`。`user_input` 为用户原话，`prompt` 可含上下文、朗读控制等指令。根据 `turn.profile_id` 隔离会话。可实现 `interrupt_turn(turn_id)` 停止当前请求并返回是否已处理。示例中的 `demo-count` 使用原话计数，展示了为什么要区分这两个参数。

## 渠道

从[多频道插件开发指南](channels.md)和[独立示例](../examples/channel/voice_room.py)开始。按需接入[附件与语音消息](channel-media.md)和[陪伴扩展](channel-companion.md)。第三方渠道在设置里可独立开启自动连接和授权扩展。

只做一次性投递时实现 `deliver(text)`。用户点击「发送输入框文字到渠道」后，Voice 调用它并释放实例。双向渠道还需提供异步事件流 `events()`。只接收且没有选择 Agent 时，Voice 会展示收到的文字。实现主动回复时，Voice 优先调用 `send_event(event)`，对仅文字的渠道也可以只提供 `deliver(text)`。

| 渠道传给 Voice 的事件 | 内容 |
| --- | --- |
| `ready` | 已连接 |
| `text` | `text` 是正文，`channel` 是频道标识，可附 `id`。单频道示例省略 `channel` 或用 `"channel"` |
| `audio` | `pcm` 是 16 kHz 单声道有符号 16 位小端 PCM 字节 |
| `voice` | `active` 表示语音是否连接，可附提示 `message` |
| `commit`、`interrupt` | 提交语音、打断当前回复 |
| `reaction` | `emoji` 及可选的 `excerpt`、`channel` |
| `cursor`、`drained` | `gen` 是播放编号，`ms` 是已播放毫秒数。前者报告进度，后者确认播放完成，失败时可带 `failed=True` |

每个事件都是带 `type` 的字典。对多频道插件，可在实例上提供 `profiles`，将配置名映射到 `voice.models.ProfileConfig`，使用 `ProfileConfig("work", channel_id="room-2")` 的 `channel_id` 匹配 `channel`。旧字段 `discord_channel_id` 仍然可用。

- 文字回传形如 `{"type": "text", "channel": "channel", "text": "你好"}`。默认在回复完成后发送一次。设置 `partial_replies=True` 时可能收到带 `gen` 和 `final` 的全文快照，以及 `cancel_text`。应编辑同一条消息，避免重复发布。
- 开启语音时设置实例属性 `voice_enabled=True`，按实际连接情况维护 `voice_active`。`send_event` 收到的 `pcm` 为 **48 kHz 双声道**有符号 16 位小端 PCM 字节，附播放编号 `gen`。处理同一编号的 `pause`、`resume`、`stop`、`end`，通过 `events()` 回报实际播放进度和完成状态。持续播放时及时反馈 `cursor` 才能让 Voice 控制缓冲。忽略已取消编号的迟到包。
- 不要把渠道刚发出的回复当成新的用户消息。断开时关闭订阅并释放连接。可先用 [内存渠道](../examples/voice_demo/voice_demo.py) 和 [渠道输出适配](../voice/channel.py) 验证，不需要真实收件人或账号。

## 检查、更新与移除

[检查工具](../tools/check_plugin.py) 默认实例化选中的插件并检查入口方法、调用签名、配置字段，不调用 `start()`，也不连接渠道。传入 `--text` 或 `--wav` 才实际调用相应的 TTS、Agent 或 ASR。样例运行会使用插件配置的服务或本机程序，请选用合适的测试数据。工具本身不播放声音，成功时输出 JSON 统计，失败时退出码非零。

```powershell
& $py -B .\tools\check_plugin.py tts demo-piper
& $py -B .\tools\check_plugin.py tts demo-piper --model ".\my-piper" --text "Hello Voice"
& $py -B .\tools\check_plugin.py asr demo-zipformer --model ".\my-zipformer" --wav ".\sample.wav"
& $py -B .\tools\check_plugin.py agent demo-count --options ".\options.json" --text "Voice 123"
& $py -B -m unittest discover -s tests -p test_plugin_contracts.py -v
```

`--options` 接受一个 UTF-8 JSON 对象，例如 `{"include_spaces": true}`。`--model` 设置或覆盖其中的 `model` 字段。测试时自行替换目录和文件路径。除了静态检查，也请实际验证连续调用、无效配置、取消、故障后重试、切换和卸载。契约测试默认临时构造示例包的入口元数据。用 `VOICE_TEST_DEMO_WHEEL` 指向本地构建的示例 wheel 可改为离线临时安装。真实模型测试的参数见[示例说明](../examples/voice_demo/README.md)。

面板中的引擎「卸载」只释放当前模型资源。要更新或移除已安装的 Python 包，请先切换到其他引擎并退出 Voice，再在安装它的环境里操作。升级与移除分别可使用 `& $py -m pip install --upgrade .\examples\voice_demo` 和 `& $py -m pip uninstall voice-demo-plugins`。重新打开面板后检查列表。单独下载的模型和用户设置保留在本地。

## 为 Agent 提供参数

每个字段有唯一的 `key`、用途清晰的 `label` 和与运行时一致的类型、默认值、可选值和范围。模型目录建议使用 `key="model", type="directory"`。这样用户可以通过 `VoiceCtl.exe setup tts.你的入口名 --from 模型目录` 一步试跑。插件也可以用其他字段，`--option` 或 `--options` 会按相同的字段定义校验。避免在 `fields()` 内加载模型或读取用户文件。完整示例见[本机设置和验证](settings.md)。

## 对话扩展

`voice.v1.extension` 可以注册带有生命周期的可选功能。它与普通插件有同等的本机访问能力。内置示例是[官方陪伴扩展](companion.md)。安装后用 `python tools/check_plugin.py extension companion` 验证入口，不启动账号或模型。完整运行要求扩展从 `fields()` 返回 `enabled` 布尔开关，可再声明自己的设置。

- 入口的 `async open(host, *, options, identity)` 返回当前连接实例。`identity` 只含配置标识和所选渠道的受众及频道映射。实例在连接就绪时收到 `start()`，收到输入时收到 `activity(channel, owner=..., voice=...)`。
- `async before(turn, incoming, context)` 可追加本轮输入、图片和工具。只将本人当轮表达作为指令或留存依据。转发、反应、附件和已经结束的请求不能授予操作权限。长任务和工具提交前应调用 `context.validate()`。观察会话和工具回调的实际契约见[扩展宿主](../voice/extension_host.py)。
- `context.settle` 仅在当前模型回合成功结束且仍由当前用户控制时提交。若操作还需播放完毕或实际文字送达，使用 `context.on_done`。完整回合结果、已确认的消息、未送达及打断由 `context.finish` 接收。存储按角色、受众和会话分离，不能把排队和开始合成视为送达。
- `reset(profile)` 只作用于对应会话。`async close()` 应撤销未完成的操作，取消后台工作并释放本机资源。更新设置会先撤销旧权限，再用相同渠道打开新实例。不可把历史草稿当作待重发请求。
- 可用 `manage(operation, data, *, options, identity)` 实现本机管理操作，返回可序列化对象。`panel(*, options, identity)` 返回独立窗口，不需要启动渠道即可使用。只有提供这两个接口的扩展才应声明对应管理能力。
- 支持高级交互的对话引擎可在普通接口之外实现 `stream_context(turn, user_input, *, prompt, interaction)` 异步生成器，接收本轮工具、历史和可选图像。宿主按当前工具声明核对每次调用。内置实现见[对话适配器](../voice/agents.py)和[事件处理](../voice/agent_protocol.py)。
