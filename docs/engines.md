# 语音引擎和设备

只配置语音识别即可使用右 Alt、面板录音和 WAV 转录。想朗读或听语音回复时，在「设置 → 添加功能…」选 Windows 系统语音或已安装的合成引擎。选好后才显示「朗读」、语音合成设置、音量、语速和 T3 回复朗读。也可以点「复制给 Agent」，让能操作本机的 Agent 按[模型名称或目录](settings.md)配置。

## 已有模型

在「设置」选择引擎，打开「配置 → 从模型目录自动填写」。选择安装目录或已解压的模型目录。可识别 Breeze、Omni、Qwen3-ASR、VITS 和转导器。遇到多份权重可逐项选择。模型路径会先填入窗口，保存前可取消。参考音色需要自行指定。Breeze 的「音色」页用于参考音频和逐字稿，「调音」页用于采样参数，端口在「服务」页。

## 本地听写

最短路径是「控制 → 设置本地听写」。有解压目录就直接选目录。只有点击「下载并启用」时才从 GitHub 获取公开模型。默认保存到当前用户的 `%LOCALAPPDATA%\VoiceFramework\Models`，可以在下载前换目录。安装过程约需 2 GB 空间，完成后可离线运行。

也可以让 Agent 运行 `VoiceCtl.exe setup qwen3-asr --download`。命令会在成功识别测试音频后保存设置。`VoiceCtl.exe setup auto --from "E:\Models\Speech"` 可以从指定目录识别现有模型。查看更多[接入和撤销方法](settings.md)。

也可以在其他设备下载 [sherpa-onnx 的 Qwen3-ASR 0.6B INT8 压缩包](https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25.tar.bz2)，复制到目标电脑，选择「导入压缩包」。此入口核对指定版本的长度和 SHA-256。不同版本或自己转换的模型请选「选择已解压的模型目录」。

| 核对项 | 值 |
| --- | --- |
| 归档字节数 | `878702423` |
| SHA-256 | `393f8a14e2f5fb96746aaab342997a40641001fbd5bf9592a080a8329178ee96` |
| 推理文件 | `conv_frontend.onnx`、`encoder.int8.onnx`、`decoder.int8.onnx` |
| tokenizer 子目录 | `vocab.json`、`merges.txt`、`tokenizer_config.json` |

上游提供[导出和文件结构说明](https://k2-fsa.github.io/sherpa/onnx/qwen3-asr/export.html)与[原模型说明](https://huggingface.co/Qwen/Qwen3-ASR-0.6B)。快速设置使用 CPU，成功加载后再保存选择。已存在同名目录时可直接选它，或把新模型放在其他目录。取消、校验失败或模型加载失败不会替换之前的设置。停用识别时仍然可以朗读。

「设置 → 语音识别 → 配置」还能自选前端、编码器、解码器、线程数和热词。使用完整版 ONNX 时可选 `encoder.onnx` 与 `decoder.onnx`。设备提供方需与实际安装的推理运行库匹配。若使用 [ONNX 编码器与 GGUF 解码器](https://github.com/HaujetZhao/Qwen3-ASR-GGUF)，可以在「GGUF」设置中指定已有的 Python 解释器，由 Voice 直接运行混合推理组件。解释器需能导入 `qwen_asr_gguf.inference` 及对应推理依赖，也可以用当前环境。无需启动 CapsWriter 客户端。此兼容接口沿用 `ASREngineConfig` 与 `QwenASREngine`，未随包分发第三方混合推理库。只有 GGUF 文件时不能代替 ONNX 编码器。

### 让 Qwen 按读音复听专名

使用「ONNX 编码器 + GGUF 解码器」时，在「设置 → 语音识别 → 配置 → GGUF」勾选「按读音复听专名」，填写「复听词表」。每行写一个想要的拼法。可用竖线添加读音别名，用三个波浪号列出附近出现时要跳过的词。

~~~text
海兰|海蓝 ~~~ 画室|海蓝色
CloudPad|克劳德派
Qwen3|困三|Queen 三
~~~

Voice 先按原来的设置识别。只有发现疑似专名，才把本段最多八个候选拼法提示给同一个模型，重听一次原声。只采纳复听确认、位置也对得上的专名，保留周围的原话和标点。复听无结果、超时或出错会保留首遍文字。取消听写仍会丢弃本次识别结果。复听会让命中的片段多等一次解码，不需要加载第二个模型。

「术语及热词」仍会提示每一段，长词库建议只放在「复听词表」。右 Alt 的[听写文字校正](dictation-text.md)仍在识别完成后执行，其中的替换规则不会自动送给模型。清空复听词表或取消勾选就能停用，原有 Sherpa ONNX 与其他识别引擎不受影响。

面板与 VoiceCtl 共用 `asr.qwen3_asr` 的 `relisten` 和 `relisten_words` 字段。复听默认关闭。

## 右 Alt、长录音和文件

- 在「设置」里可以关闭右 Alt，或改为「按住说话」。默认单击切换，键盘自动重复不会重复开关。启用后右 Alt 由听写使用，左 Alt 仍可正常使用。如果已有其他听写软件，请让同一时刻只有一个软件处理右 Alt。
- 停录后的「识别中」提示不会抢焦点。连续录音时，点「历史」可按时间和状态查找本次运行的转录。未能自动输入时，请核对目标窗口再复制，避免重复输入。
- 普通窗口默认使用 Windows Unicode 输入，保留剪贴板。对只接收粘贴的编辑器，可在「听写文字和输入方式」选择 Ctrl+V，或每行填一个进程名。临时粘贴使用 [Windows 剪贴板历史排除标记](https://learn.microsoft.com/en-us/windows/win32/dataxchg/clipboard-formats)。遇到禁止记录或同步的内容、文件、富文本或无法还原的格式时，Voice 保留原剪贴板并改用直接输入。只支持粘贴的编辑器可能需要从「历史」复制。粘贴过程中若复制了新内容，以新内容为准。第三方剪贴板工具可能另有记录。
- 本机听写诊断位于设置文件旁的 `logs/dictation-<配置文件名>.log`，达到 256 KiB 时轮换，保留一份 `.log.1`。记录时间、会话短编号、内置识别引擎或插件类别、字数、耗时、焦点与投递状态等。应用只区分 T3 和其他程序，不写入进程原名、窗口标题、录音、转录正文或原始报错。关闭 Voice 后可删除这些日志。
- 面板录音和 WAV 文件只返回转录。内置识别器接收单声道或双声道 16 位 PCM WAV。分段接口使用 16 kHz 单声道 PCM，长段会优先在安静处切分。支持上下文的引擎能收到前一段的提示。识别中断时可以复制已经完成的前段。
- 在「设置 → 设备、断句和称呼」里选择麦克风或手填设备名。启用合成后还可选择扬声器。选择「系统默认」可跟随 Windows。同名设备会附编号，拔插后若编号对应的设备变了，请重新选择。若设备不接受 16 kHz 单声道，Voice 会尝试按设备默认采样率打开，必要时接收立体声，然后连续转换。Windows 隐私设置需要允许桌面应用访问麦克风。

## 切换模型和释放显存

- **从 Omni 换到较小的识别模型**。在「设置 → 语音识别」选择已配置的 Qwen3-ASR。原模型正在驻留时，Voice 会先释放桌面和频道持有的旧模型，再加载新模型并恢复收音。只改「频道会话」中的识别选项时，桌面默认选择保持不变，下一次听写仍会按桌面选择加载。
- **不用识别时**。点「卸载」释放模型并暂停频道收音。频道连接、文字回复和合成保留。点「加载」可恢复频道识别。右 Alt、面板录音和文件转录仍能按需加载桌面模型。正在收音、识别或试运行时，等本次任务结束后再切换。
- **不用播报时**。在「语音合成」点「卸载」停止桌面和频道播报。识别与文字对话继续，重连、后台朗读或取消静音不会重新加载。点「加载」恢复。只希望暂时停声并保留模型时可以用「静音」。
- **长期只用识别时**。在「语音合成」的引擎列表选「不启用」，或让 Agent 执行 `VoiceCtl.exe set engines tts=`。相关控件会收起，音色参数、常用文本和自动朗读项目保留。当前任务还在使用语音时，面板先保留停止操作，任务结束后再收起。卸载失败时仍能在设置中重试。
- **正在加载时**也可以点「卸载」。Voice 会同时取消桌面与频道的启动请求。若显示「卸载未确认」，检查插件后再次点「卸载」。卸载不会删除模型文件，也不会关闭自行启动的外部服务。
- 两项「启动时加载」开关和静音设置都保留。要为单次启动跳过合成预加载，可在 PowerShell 中运行 `$env:VOICE_START_WITHOUT_TTS = "1"`，再启动 Voice。该值不写入设置，关闭此 PowerShell 窗口后按原方式启动即可。

## 另两种识别方式

**Qwen3-Omni-30B** 支持音频和分段 JSON 返回，可识别语气和停顿。识别器产生的语气元数据只用于对话理解。听写、复制、重试、T3 正文和可见的 Discord 转录按正文处理，保留用户实际输入的括号。已有兼容的本机服务时，只填本机端口，默认 28090，程序路径留空。服务需提供 `/health` 和支持 `input_audio`、`response_format=json_schema` 的 `/v1/chat/completions`。如果要由 Voice 管理服务，选择兼容的 `llama-server.exe`、GGUF 模型和音频投影文件，再根据显存调整 GPU 层数和放在 CPU 上的 MoE 层数。不同构建的音频支持及命令参数可能不同，详见[适配器](../voice/local_asr.py)。Voice 自己处理右 Alt 与录音。

**CapsWriter** 是已有识别服务的兼容选项。可指定 WebSocket 端口，默认 6016。程序留空表示连接已启动的服务，也可选择服务端程序。只需服务端，不要另开处理右 Alt 的客户端。Voice 不会关闭由其他程序启动的服务。

## 朗读和试听

Windows 系统语音使用本机 SAPI 音色。如果中文或英文发音不合适，请在「设置 → 语音合成 → 配置」切换支持该语言的音色。试听文字可以改。点「试听并保存」会先播放，只有播放完成才保存新选项。单击「保存」则直接保存。音量即时生效，语速变化会影响后续生成的声音。

Breeze TTS 2 需要独立的[推理程序](https://github.com/HoppouAI/Breeze-TTS-2.cpp/releases/tag/v0.1.7)、适配权重和有权使用的参考声音。按下列步骤配置。

1. 选择程序和模型文件，或选一个含 `runtime/breeze-tts-2-v0.1.7-windows-x64-vulkan/breeze-server.exe` 及 `models/breeze-tts-2-q8_0.gguf` 的安装目录。
2. 想用已有服务时勾选「连接已有本机服务」。HTTP 端口默认 28088。WebSocket 填 0 会选择 HTTP 端口加一，填 −1 使用 HTTP 流。不要让两个程序管理同一端口。
3. 在「音色」选择「中文」或「English」，分别选择参考 WAV 并填入和录音对应的逐字稿。原有音频与文字沿用为中文。可以在两套之间来回编辑，点「保存」一起保存并启用当前选中的一套。「试听并保存」会在试听成功后保存。两套共用模型、随机种子、温度、CFG、Top K 和 Top P。
4. 日后切换只需选语言并保存。同一 Breeze 服务上的 Discord 从下一次合成开始使用新音色，当前播报不受影响。选择保持到下次手动切换，混合语言的回复也使用选中的音色。停止只取消当前播放。卸载会释放由 Voice 启动的服务。

选中的参考声音会交给本机 Breeze 服务注册并缓存。由 Voice 启动时，声音缓存和服务日志位于 `%LOCALAPPDATA%\VoiceFramework\Breeze`。使用独立的 `Voice.profile` 时存入下面的 `Voice-配置名` 目录。

[Breeze 模型许可](https://huggingface.co/BreezeBlue/Breeze-TTS-2/blob/main/LICENSE)对研究、非商业用途及商业授权有单独约定。Voice 的 MIT 许可不覆盖这些权重。请在使用前自行核对适用许可和参考音频授权。

## 可选的 Ming-3.0-tts-tiny

便携包的 `addons/ming-tiny` 内有独立的插件 wheel。在 Voice 目录打开 PowerShell，执行下列命令。前两步只安装插件和读取说明，无需模型或显卡。

```powershell
.\VoiceCtl.exe plugins install ming-tiny
.\VoiceCtl.exe tts-skill ming-tiny
.\VoiceCtl.exe schema tts.ming-tiny
```

完全退出并重开 Voice，在「设置 → 添加功能…」选择 `ming-tiny`。已启用朗读时直接在「语音合成」切换。准备可信的 Ming 模型目录、兼容的上游源码和独立的 Python/CUDA 推理环境。量化版还需模型目录提供相应的 `quant_runtime`。这些目录中的 Python 代码会以当前用户权限执行。请自行核对模型许可和参考声音授权。

- 混合模式与纯克隆模式需要至少一组中文或英文参考 WAV 及对应逐字稿。自由风格模式可以不填逐字稿。按文本自动选择参考声音时，有汉字优先中文，缺一组时复用已有参考音频。
- 由 Voice 管理时，服务默认监听本机 `127.0.0.1:28096`，每次启动独立验证身份。运行库输出留在 `%LOCALAPPDATA%\VoiceFramework\MingTiny` 下的服务日志，自定义配置名使用独立子目录。第三方库可能写入本机路径，请勿直接公开日志。
- 选择「连接已有本机服务」时，请只连接自己信任的本机 Ming 服务。它将收到合成文字、风格、参考声音路径与逐字稿，进程由启动者管理。
- 要移除插件，先切回其他引擎并退出 Voice，运行 `VoiceCtl.exe plugins remove voice-ming-tiny`。可用 `VoiceCtl.exe plugins rollback` 恢复上一次插件列表。

## 实时对话的断句

「设备、断句和称呼」中可指定输入、输出设备。留空使用系统默认。没有辅助模型时按声音能量判断起止。嘈杂环境可调整阈值或启用户外模式。可选模型均在 CPU 运行。

- [Silero VAD](https://k2-fsa.github.io/sherpa/onnx/vad/silero-vad.html) 用于判断是否有人声，选择兼容 16 kHz 输入的 `silero_vad.onnx`。
- [中英文流式 Paraformer](https://k2-fsa.github.io/sherpa/onnx/pretrained_models/online-paraformer/paraformer-models.html) 用于预识别、判断句意是否说完和区分插话与附和。选择含 `tokens.txt`、`encoder.onnx` 及 `decoder.onnx` 的目录，也支持对应的 INT8 文件。最终转录仍由选定的识别引擎完成。

戴耳机可减少播报被麦克风重复收录。要暂时保留输入和文字回复，点「静音」。要在朗读中结束当前回复，点「打断」。
