# VoiceCtl 设置和试运行

在 Windows 便携包里，从 `Voice.exe` 同级目录运行 `VoiceCtl.exe`。它和桌面面板使用同一份本机配置，面板开着时也能读写。首次接入可以先读[给 Agent 的快速指引](agent-quickstart.md)。

## 最短路径

要在一台空白电脑上启用中英文合成和听写，可以让 Agent 执行以下两条命令。首次使用会下载公开模型，先运行 `catalog` 可核对大小、来源和当前安装状态。

```powershell
.\VoiceCtl.exe setup melo-zh-en --download
.\VoiceCtl.exe setup qwen3-asr --download
```

已有模型时可以离线完成。下面的路径是例子。

```powershell
.\VoiceCtl.exe detect "E:\Models"
.\VoiceCtl.exe setup auto --from "E:\Models\LocalVoice"
.\VoiceCtl.exe setup zipformer-en --archive "E:\Packages\zipformer.tar.bz2" --keep-selection
.\VoiceCtl.exe verify asr.transducer --language en --wav "E:\Examples\sample.wav" --expect hello
```

`setup` 先确定模型和参数，再执行实际推理，成功后才更新配置。只做一次选择或修改设置可以用 `set`。两者分别适用于「帮我接入并试一下」和「将已验证的选项切到这里」。

| 命令或选项 | 结果 |
|---|---|
| `catalog` | 当前安装的 ASR、TTS，已有模型和下载来源。短名包括 `qwen3-asr`、`melo-zh-en`、`piper-en`、`zipformer-en` |
| `detect 目录` | 检查该目录、直接子目录和 models 层的常见结构。返回候选引擎、可推断参数、缺项和重名文件 |
| `setup 组名 --from 目录` | 从已有文件推断设置。目录型第三方插件可用 `model` 参数。多个权重用 `--option` 指定 |
| `setup 短名 --download` | 下载指定模型并验证。可用 `--models-dir` 选择父目录，已有完整模型优先复用 |
| `setup 短名 --archive 文件` | 按已知包结构离线导入。Piper 另需 `--lexicon 词典文件`。下载和导入均不覆盖已有的不完整目录 |
| `--dry-run` | 返回参数、计划和缺项，不下载、不推理、不写入 |
| `--verify-only` | 运行探测但保留原设置。已经准备的模型文件仍然留在磁盘 |
| `--keep-selection` | 通过验证后保存备用配置，当前引擎选择保持不变 |
| `--option 键=值`、`--options 参数.json` | 可重复传入单项，或传一个只含当前引擎参数的 JSON 对象。使用 `-` 从标准输入读取 |
| `verify asr`、`verify tts` | 用当前选择进行实际推理。也可以直接验证完整的设置组名 |
| `--language zh`、`--language en` | 选择测试语言。合成可以指定 `--text`，识别可以提供 `--wav` 和 `--expect`。耗时模型可调整 `--timeout` 秒数 |

合成探测在内存检查非空音频、采样率、峰值、首段时间和正常结束，不通过扬声器播放。识别探测默认在内存生成测试样音。使用自己的 WAV 时返回长度和预期文字是否命中，命令结果不回显该文件的转录。无匹配系统声音时请提供同语言样音。第三方引擎仍按自身配置处理输入。

`verification.reused` 表示是否复用了桌面已驻留的内置引擎。如果已有服务不能复用，试运行可能需要独立加载并占用额外资源。引擎的启动与首段延迟在 `load_ms`、`first_audio_ms`、`total_ms` 中记录。核对 `verification.engine` 和测试内容后再确认接入。失败时原选项保持不变。

## 参数管理

```powershell
.\VoiceCtl.exe list
.\VoiceCtl.exe schema tts.breeze
.\VoiceCtl.exe tts-skill
.\VoiceCtl.exe tts-skill breeze
.\VoiceCtl.exe asr-skill
.\VoiceCtl.exe asr-skill omni_30b
.\VoiceCtl.exe get tts.breeze temperature cfg_scale top_k top_p seed
.\VoiceCtl.exe setup tts.breeze --option temperature=0.74 --option cfg_scale=1.1 --keep-selection
.\VoiceCtl.exe set desktop speed=1.15 volume=70
.\VoiceCtl.exe devices
```

| 设置组 | 面板里的内容 |
|---|---|
| `desktop` | 右 Alt 开关与按住模式、T3 直聊、过程播报、全局停止、音量、语速、静音、启动预加载、启动时自动连接 Discord（`auto_connect_discord`） |
| `engines` | 当前 ASR、TTS、Agent 和渠道 |
| `audio` | 输入输出设备、称呼别名、VAD、辅助断句、户外模式 |
| `dictation` | 热词、读音替换、简繁、标点、粘贴方式及应用例外 |
| `t3`、`reading` | 启动器、项目朗读选择和常用朗读文本 |
| `asr.名称`、`tts.名称` | 模型与运行时文件、设备和推理参数 |
| `agent.名称`、`cli.后端` | 对话后端和分开保留的命令行选项 |
| `channel.discord` | 频道、模型共用、思考等级、快捷档位、语音转录、附件和凭据文件位置 |
| `extension.名称` | 已安装扩展声明的设置，包括 `extension.companion` 的角色和留存选项 |

以实际安装的 `list` 输出为准。`schema 组名` 包含字段名、标签、类型、范围、选项和默认值。`get 组名 字段…` 可以只读必要的参数。文件名、项目、参考逐字稿和人格资料可能包含本人信息，请勿直接粘贴到公开日志或工单。

### Breeze 中英文参考音色

`tts.breeze` 的 `ref_language` 默认是 `zh`。中文沿用原来的 `ref_audio` 与 `ref_text`，英文使用 `ref_audio_en` 与 `ref_text_en`。可用 `apply` 一次写入同一套的音频路径和逐字稿。切换前用 `verify` 临时选用英文核验，成功后再切换。返回的 `undo_id` 可用于撤销。

```powershell
.\VoiceCtl.exe get tts.breeze ref_language
.\VoiceCtl.exe verify tts.breeze --option ref_language=en
.\VoiceCtl.exe set tts.breeze ref_language=en
.\VoiceCtl.exe set tts.breeze ref_language=zh
```

`--language` 只指定试读样句的语言。未指定时，Breeze 使用所选音色对应的语言生成样句。

### 一次修改、验证和恢复

`apply` 使用按组命名的 UTF-8 JSON 对象。下面的例子只改两个组里列出的字段。

```json
{
  "desktop": {"speed": 1.1, "narrate": false},
  "tts.breeze": {"top_k": 48, "temperature": 0.76}
}
```

```powershell
$plan = .\VoiceCtl.exe apply .\settings.json --dry-run | ConvertFrom-Json
if (-not $plan.ok) { throw $plan.error }
$change = .\VoiceCtl.exe apply .\settings.json --if-revision $plan.revision | ConvertFrom-Json
if (-not $change.ok) { throw $change.error }
.\VoiceCtl.exe get tts.breeze top_k temperature
if ($change.undo_id) { .\VoiceCtl.exe undo $change.undo_id --dry-run }
```

确认需要撤销时去掉最后一行的 `--dry-run`。`revision` 是整份设置的版本。如果有人先改过设置，带 `--if-revision` 的操作会拒绝写入。先重新获取当前值，再合并用户需要的字段。`undo` 只复原被该次操作改动的部分，保留同组的其他后续调整。遇到同一字段冲突时不会强行覆盖。

设置回退文件只在本机保存，可能含改动前后的参数。模型下载、插件安装、已传给其他程序的输入、外部动作和扩展数据库都不在设置撤销的范围内。可通过 `plugins rollback` 回退便携版插件环境。更改模型或插件前请保留能正常工作的版本。

日常电脑权限使用 `extension.companion` 的 `computer_binding`，留空关闭。启用前请核对[访问范围、风险与撤销方法](companion.md#日常电脑权限)。

### 当前会话

`status` 会返回正在运行的面板、会话、模型、可选项和本次显示的 `token`。这是实例、会话编号和控件版本构成的短期标识。每次操作前重新获取，可以防止把刚才选的模型用到另一个会话。

```powershell
$live = .\VoiceCtl.exe status | ConvertFrom-Json
$room = $live.sessions.channel
if ($room -and -not $room.pending) {
    .\VoiceCtl.exe session channel effort=high --scope $room.token
}
.\VoiceCtl.exe status
```

会话可以选 `desktop` 或 `channel`。可调整 `profile_id`、`provider`、`model`、`effort`、`asr_engine`、`barge`、`outdoor_enabled`，具体取决于当前后端和连接。`queued` 只说明面板已收到请求。等 `pending` 为假后对照当前值，遇到切换失败时检查面板提示。更改默认配置不会重定向已经连接的渠道。听写期间更改热键和投递方式会在本次听写结束后应用。

### 插件

陪伴扩展的影视设置属于 `extension.companion`。用 `afterimage` 开关接入，`afterimage_program` 指向可信的程序文件，`afterimage_home` 留空沿用资料库默认位置。陪看频率也可在同一设置组通过 `game_capture_interval`、`game_send_interval`、`screen_capture_interval`、`screen_send_interval` 和 `watch_silent` 查询、预演、应用和撤销。见[影视讨论](companion.md#影视讨论)和[主动展示](companion.md#主动展示)。

```powershell
.\VoiceCtl.exe plugins list
.\VoiceCtl.exe plugins install ".\Downloads\my_voice.whl" --offline
.\VoiceCtl.exe schema tts.my_voice
.\VoiceCtl.exe setup tts.my_voice --from "E:\Models\MyVoice"
.\VoiceCtl.exe verify tts.my_voice --text "你好，今天风很轻。"
```

随包插件可用 `plugins install companion` 或 `plugins install ming-tiny` 离线安装。Ming 的参数用 `schema tts.ming-tiny` 查询，原生表达说明用 `tts-skill ming-tiny` 读取。卸载用 `plugins remove voice-ming-tiny`。

例子里的插件名和参数由实际安装包决定。首次安装后新命令立即可用。已运行的 Voice 从托盘完全退出并重新打开后加载新插件。开发自定义后端可参考[插件约定](plugins.md)和[可运行示例](../examples/voice_demo/README.md)。使用者只需告诉 Agent 要接入的模型或希望达到的效果，Agent 可以自己查询各个字段。
