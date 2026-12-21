# Voice 离线插件示例

这个独立的 Python 包注册四个入口点。所有示例都在本机运行。安装、查看配置和使用文字功能都不需要模型。

| 面板中的名称 | 实际功能 | 需要准备 |
| --- | --- | --- |
| `demo-count` | 根据用户原文统计字符和数字，分两次返回结果 | 无。这个 Agent 使用确定性的计数规则，没有语言模型或聊天记忆 |
| `demo-loopback` | 连接后产生一条可编辑的样例消息，在内存中接收回复，断开时清空 | 无。只支持本地文字，不登录账号，不连接网络 |
| `demo-piper` | 用 Piper VITS 从英文文本生成 WAV，Voice 负责分句、调速和播放 | 本地模型、符号表和英语发音词典 |
| `demo-zipformer` | 用 Zipformer 在 CPU 上逐段识别英文录音 | 本地模型和符号表 |

## 安装和试用

在 Voice 源码根目录打开 PowerShell，使用运行面板的 Python。已安装的 Voice 环境包含示例需要的 NumPy 和 sherpa-onnx。

```powershell
$py = ".\.venv\Scripts\python.exe"
& $py -m pip install .\examples\voice_demo
& $py -B .\tools\check_plugin.py agent demo-count --text "Voice 123"
& $py -B .\tools\check_plugin.py channel demo-loopback
```

重新打开面板，选择 `demo-count` 和 `demo-loopback`。把渠道的示例文字设为 `Voice 123` 后连接，应看到「共 8 个字符。其中有 3 个数字。」勾选 Agent 的「计入空白字符」后重新连接，字符数变为 9。关闭朗读即可静默验证。只接收时可以不选择 Agent。

## 使用英文语音

模型与词典需另外准备，放在源码仓库外。示例源码使用 MIT 许可，安装包不含模型、词典或语音样本。请分别核对所选资源的许可和使用条件。

1. 参考 [Zipformer 模型说明](https://k2-fsa.github.io/sherpa/onnx/pretrained_models/offline-transducer/zipformer-transducer-models.html)，解压 [Zipformer Small 英语模型](https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-zipformer-small-en-2023-06-26.tar.bz2)。在 `demo-zipformer` 设置里选择含 `tokens.txt` 和 `encoder-*.onnx`、`decoder-*.onnx`、`joiner-*.onnx` 的目录。优先加载 `.int8.onnx` 版本。
2. 参考 [Piper Lessac 模型说明](https://k2-fsa.github.io/sherpa/onnx/tts/all/English/vits-piper-en_US-lessac-medium.html)，解压 [Lessac medium 英语语音包](https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/vits-piper-en_US-lessac-medium.tar.bz2)。在 `demo-piper` 设置里选择含 `en_US-lessac-medium.onnx` 与 `tokens.txt` 的目录，说话人编号填 `0`。
3. 在「发音词典」里选择 [英语词典 lexicon-en-us.txt](https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/lexicon-en-us.txt)，也可以把该文件命名为 `lexicon.txt` 放在 Piper 模型目录中。示例使用 sherpa-onnx 2.x 的词典模式。只解压语音包中的 `espeak-ng-data` 不能代替这一步。

下面的可选测试假设两个解压目录保留原名，位于同一个模型根目录里，词典已按第 3 步放在 Piper 目录内。把第一行改成本机的模型根目录。测试开启「固定示例发音」，关闭 VITS 的音色和时长随机采样。连续两次在内存中合成英文短句，比较实际播放格式的波形，再检查识别结果。日常使用默认保留发音变化。它不会使用麦克风、扬声器或在线服务。

```powershell
$env:VOICE_TEST_DEMO_MODELS = "D:\Models\Voice"
& $py -B -m unittest discover -s tests -p test_plugin_contracts.py -v
Remove-Item Env:\VOICE_TEST_DEMO_MODELS
```

这对英文模型用于验证接入和本地推理。识别准确度与语音、用词有关。Zipformer 每段独立解码，忽略历史提示。Piper 按分句生成完整 WAV。需要逐包返回 PCM、带上下文的识别或双向语音渠道时，参见仓库中的 `docs/plugins.md`。

## 卸载

先在面板中切换到其他引擎，退出 Voice，然后在上述环境中执行 `& $py -m pip uninstall voice-demo-plugins`。单独下载的模型和词典保留在原位置。
