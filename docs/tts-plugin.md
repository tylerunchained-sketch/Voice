# 从官方接口制作独立 TTS 插件

用户可以直接说「帮我把 XYZ-TTS 接入 Voice Framework，并完整支持它的语气控制和副语言能力」。以下给能操作本机的 Agent 使用。在目标便携目录运行 VoiceCtl，读取 UTF-8 JSON。制作和检查映射均可离线完成，不需要仓库、系统 Python 或打包工具。

## 先确认接口

1. 运行 `VoiceCtl.exe guide --tts XYZ-TTS` 和 `plugins list`。核对实际型号、版本、当前配置和已有适配器。已有可信插件时先查 `schema tts.入口名` 和 `tts-skill 入口名`，避免同名冲突。后两条会运行已安装的插件代码。
2. 根据官方文档和用户实际使用的 SDK 或服务实现，确认模型、音色、语言、许可、推理环境、需要另装的依赖和授权。核对请求样例、字段类型和默认值、鉴权、端点、返回编码、采样率和声道。不同版本或模式分别验证。文档无法确认的能力列为未验证，不能从名称猜测。
3. 用无私人内容的短句对照测试。确认语气使用预设还是自由指令、长度、适用范围、标签拼写及插入位置。确认这些能力能同时使用。不支持就声明纯文本。对不兼容的模式分别制作入口。只写核实过的映射，不执行文档脚本，不自动取得依赖、权重或声音。
4. 运行 `guide` 返回的 `tts_plugin.init`，编辑新建的 `tts.json`。根据 `check` 返回的 `missing` 补齐字段，预览协议、Skill、示例和必填设置。运行 `build` 输出一个标准 wheel。输出文件若已存在，改用新目录或提高版本号。

## 可直接构建的实例

[映射文件](tts-kokoro.json) 按 [Kokoro-FastAPI 的基础语音接口](https://github.com/remsky/Kokoro-FastAPI#core) 请求裸 PCM。只声明该映射使用的基础朗读能力。请先核对已启动的可信服务支持此接口、24 kHz 单声道 s16le 和所选音色。此例假设服务在本机 8880 端口。先检查生成的 wheel，再执行安装。

~~~powershell
.\VoiceCtl.exe tts-plugin check .\docs\tts-kokoro.json
.\VoiceCtl.exe tts-plugin build .\docs\tts-kokoro.json --out .\wheel
.\VoiceCtl.exe plugins install .\wheel\voice_tts_kokoro_http-0.1.0-py3-none-any.whl --offline
.\VoiceCtl.exe guide --tts kokoro-http
.\VoiceCtl.exe tts-skill kokoro-http
.\VoiceCtl.exe schema tts.kokoro-http
.\VoiceCtl.exe setup tts.kokoro-http --option endpoint=http://127.0.0.1:8880/v1/audio/speech --option voice=af_bella --text "Hello." --verify-only
~~~

## 映射格式 1

顶层 `engine` 是唯一的入口名，使用小写英文字母、数字和短横线。发行包为 `voice-tts-入口名`。升级保留入口名，递增三段数字 `version`。在 `source` 写公开文档版本和出处，在 `requirements` 写推理依赖与运行条件，随构建报告交付。不要在文件、代码或命令中放凭据、个人路径、语音或私有内容。

顶层可选 `sample_text` 是公开且符合音色语言的短句，`free_example` 是自由语气示例，例如 `"speak softly"`。用 `usage` 补上已核实的原生限制、标签含义和适用场景。这些内容会进入示例或对话规则，只写表达指引。紧凑提示总长不超过 2000 字。

以下是假设本地测试服务的接口说明。它接收 POST JSON，用 `phrase` 表示正文，`speaker` 是必填音色，`locale` 为固定语言。`delivery` 可省略，只接受两个字符串。服务识别两个内联声音标签，返回完整 16 位 PCM WAV。用下面两段替换草稿中的同名对象，并填写真实来源等顶层字段。

~~~json
{
  "protocol": {
    "direction_mode": "presets",
    "tone_presets": {"轻声": "softly", "兴奋": "excited"},
    "cues": ["[laugh]", "[breath]"]
  },
  "http": {
    "text": "phrase",
    "direction": "delivery",
    "audio": "wav",
    "options": ["speaker"],
    "constants": {"locale": "zh"}
  }
}
~~~

- `protocol.direction_mode` 为 `presets` 时用 `tone_presets` 将易读的单词映射到原生指令。自由语气用 `"direction_mode": "free", "max_direction_chars": 120` 替换模式和预设表，按接口填写上限（1–500）。纯文本用 `"direction_mode": "none", "cues": []`。仅有声音标签也能使用 none。标签列表逐项填写实际拼写，不可使用正则。
- `http.text` 是请求正文字段名，`http.direction` 是语气字段名。无语气能力时删除 direction。普通句省略语气，服务要求默认指令时设 `http.neutral`。每条语气作用于当前短句。模型写 `<!-- tone: 轻声 --><!-- cue: [laugh] -->你好。`，可见正文为「你好。」，适配器收到 `[laugh] 你好。` 和 `softly`。
- `options` 是运行时必填的字符串字段名，`constants` 是公开的固定标量。不可重复。端点通过设置 `endpoint` 提供，仅支持带端口的 http://127.0.0.1 或 http://[::1]，不使用代理、不跟随重定向。服务返回 HTTP 200，类型为音频或 application/octet-stream。支持 `wav`（单/双声道 8–192 kHz）和 `pcm_s16le_24000_mono`，按句接收完整响应，单句上限 32 MiB，超时 90 秒。裸 PCM 没有自描述信息，须先核实格式。
- wheel 只包含适配器、协议、SKILL.md、HTTP 映射（如有）、许可和包元数据。模型、服务、SDK、音色、运行库另备。`compact_prompt` 与原生 Skill 使用同一份声明生成，普通 Voice 对话可直接使用，支持工具的对话按需读取。不要把导入 Markdown 当成实现协议。

## 专用 SDK

遇到鉴权、嵌套参数、特殊音频格式或其他接口时，删除整个 `http`，在 check 和 build 上加 `--adapter .\adapter.py`。仅打入这个明确指定的 Python 文件。编写可无参创建的 `class Adapter`，按[插件契约](plugins.md)定义 fields、configure、start、close 和 `async def stream_pcm(self, piece)`。此异步生成器必须把 `piece.text` 和已解析的 `piece.direction` 传给实际接口，逐包 yield 24 kHz 单声道小端 16 位 PCM 字节。可用 `voice.audio.read_wav(data, 24000)` 转换 WAV。不要阻塞事件循环。导入与构造保持轻量，依赖按需加载。复杂的整回合流或无法用此声明表示的协议请按原生插件契约手写独立 wheel。

检查器只编译和静态检查自定义源码，不导入它，也不能证明其安全或可用。审查代码和依赖，单独提供兼容的受信运行环境。安装前检查 SHA-256 和 wheel 内容。插件拥有当前用户权限。

## 验收和撤销

1. 使用构建结果的 `install` 安装本地 wheel，或在 Plugins.exe 中选择该文件离线安装。与陪伴专用的 .voiceaddon 无关。源码开发环境改用该环境的 `python -m pip install --no-index 文件.whl`。在用面板需获准完全退出并重开。新开的 VoiceCtl 可直接查插件。
2. 执行 `guide`、`schema`、`tts_skill`。核对协议、规则来源和版本。若 `source=custom`，保留用户导入的文档。便携版可再运行 `.\runtime\python.exe -B .\tools\check_plugin.py tts 入口名`。
3. 准备单独的 options.json，例如 `{"endpoint":"http://127.0.0.1:9000/say","speaker":"a"}`。运行 `dry_run`，补齐 missing。按实际语言更换样例。先用 `setup 组名 --options options.json --verify-only --text "你好。"`，再用构建结果的 `probe` 验证表达。逐个预设、标签和自由指令核对 `verification.visible`、`spoken`、`direction` 和服务端实收参数。仅用公开测试句，回执会包含文字。验证音频非静音，语气听感另行试听。只有真实模型已运行才能报告模型验证成功。
4. 确认后运行 `setup`，可附加预演的 `--if-revision`。试跑成功才写入并切换。保留 `undo_id`。执行 `verify`，按需将 `--text` 和测试句替换为 `--expression` 和带标记的短句。切换后再次运行 `tts-skill`。失败时停止切换，核对原设置，必要时回退刚安装的插件。
5. 移除前按倒序执行 `undo 编号` 或切换到另一引擎。再用 `remove` 卸载发行包。便携版 `plugins rollback` 在最近两份插件列表间切换，不能撤销设置或第三方副作用。源码环境用对应 Python 的 pip uninstall。
