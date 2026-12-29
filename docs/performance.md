# Voice 资源开销与实测

分支 `perf/voice-resources`，对照提交 `0f299a8`。同一台 Windows 11 电脑，Ryzen 7 9850X3D、32 GiB 内存、RTX 5090、CPython 3.15.2。记录日期为 2026-12-29。结果与硬件、驱动、后端和并发负载有关。

## 怎么用

日常使用直接保留原来的设置。工作进程、音频处理、热词匹配和显示优化都会生效。大模型仍按原来的预加载选择启动。

想把显存让给其他程序时，在「设置 → 语音识别」或「语音合成」中打开「配置 → 资源」，分别设置[空闲释放](engines.md#空闲释放)。默认 0。对于经常用右 Alt、偶尔朗读的场景，建议优先让大型合成模型在空闲 15 到 30 分钟后释放。需要快速语音接话时，可保留常驻。调整等待时间不用重新连接频道。

## 框架和音频路径

同版本依赖、各自独立的新进程，交替运行两个检出目录。下表为中位数。一小时模拟各 3 次，其他场景各 5 次。内存使用 Windows 工作集，私有提交量单列。提交量包含系统承诺提供的私有内存，不能直接当成当前物理内存或与显存相加。

| 场景与指标 | 原版 | 此分支 |
| --- | ---: | ---: |
| 实际工作进程启动到 `ready` | 675 ms | 270 ms |
| 上述启动消耗的 CPU 时间 | 656 ms | 203 ms |
| 就绪时工作集 | 111.25 MiB | 41.55 MiB |
| 就绪时私有提交量 | 1,045.36 MiB | 24.49 MiB |
| 就绪时线程 / 句柄 | 41 / 343 | 11 / 287 |
| 独立空白面板工作集 | 69.46 MiB | 69.76 MiB |
| 3 分钟 16 kHz 单声道文件，峰值工作集 | 127.89 MiB | 56.32 MiB |
| 3 分钟 48 kHz 双声道文件，峰值工作集 | 311.70 MiB | 114.61 MiB |
| 上述双声道文件，热态预处理 | 129.57 ms | 70.17 ms |
| 3 分钟静音，默认能量检测前端 CPU 时间 | 297 ms | 47 ms |
| 3 分钟持续发声，同一前端 CPU 时间 | 406 ms | 47 ms |
| 桌面及频道各 1,024 个文字增量，离屏 Qt 处理时间 | 130 ms | 44 ms |
| 1 小时实时对话，待识别 PCM 缓冲峰值 | 109.86 MiB | 0.79 MiB |
| 上述实时对话，进程峰值工作集 | 254.19 MiB | 46.93 MiB |
| 1 小时朗读，播放时间记录数 | 360,000 | 4 |
| 上述朗读，设备回调与最终进度查询的 CPU 时间 | 1,266 ms | 766 ms |

- 启动测量只计语音工作进程。面板、启动器、模型子进程和渠道的运行库各有自己的开销。空白面板的工作集和启动速度基本持平。
- 读取模型配置时不再初始化 PortAudio。单独启动 `voice.runtime --describe asr qwen3_asr`，原版 3 次中位约 705 ms，按需加载音频库后约 266 ms，进一步分开设置查询与麦克风初始化后 5 次中位约 164 ms。实际收音进程仍在发出就绪信号前准备好 PortAudio。
- 原版启动时导入 NumPy 和 SciPy，两个 OpenBLAS 线程池在这台电脑上合计创建了 30 个额外线程。现按需加载库，音频进程默认给 OpenBLAS 一个线程，保留显式的线程环境设置。ONNX、GGUF、PyTorch 等推理库仍可使用自己的线程或 GPU。纯文字对话不创建播放线程。
- 文件场景用真实读取、下混、重采样、切段流程，末端用校验器代替推理。每份文件新旧版本都输出 5,760,000 字节，逐段对照与整体校验一致。单声道热态 4.51 → 4.70 ms。工作进程已经就绪但还没有加载转换库时，首次双声道处理 132 → 483 ms，计入启动导入的首次任务合计 740 → 679 ms。非原生麦克风会在录音开始后后台准备转换器，保留准备期间和松键前的音频。只支持整份 WAV 的旧插件仍会收到完整文件。
- 实时前端快速送入 5,625 包 32 ms 的合成信号，包含收音逻辑，未计入最终识别推理。在一小时测试中，每秒送入一包，解码器跟得上输入。144 段合计 115,200,000 字节，校验一致。识别落后时仍需保留未处理的声音。朗读模拟每 10 ms 一次设备回调，设备延迟设为 25 ms，只有结尾查询进度。
- 设备和窗口状态用事件唤醒。相同配置下再次启动会唤起原窗口。在独立 Qt 消息循环中等待 10 秒，原来的窗口唤起检查触发 49 次，修改后 0 次，发送信号后都能唤起窗口。桌面文字回合结束、静止的对话前端、内置 Discord 和 QQ 的连接状态都可以等待通知。对只提供普通就绪标志的旧渠道保留原检查方式。

## 真实模型与显存

### 默认 Qwen3-ASR 0.6B 的长段内存

5 分钟模拟右 Alt 测试中，原 CPU 后端读完前两段后工作集升到约 2.8 GiB，随后保持稳定。只在 Sherpa 的普通 `cpu` 路径关闭按输入形状保留的内存分配计划，并把算子内线程的自旋等待限制为 25 微秒。保留内存池、模型精度、4 线程测试配置和原来的最大分段长度。自选提供方配置、GPU 和 GGUF 路径不套用这个设置。

用同一份 Qwen3-ASR 0.6B INT8、同一运行库分别启动 3 次，仅切换 Sherpa 会话参数。每次先识别 6 段短样，再把 Windows 系统语音和静音组成的 5 分钟录音按原规则分成 13 段连续解码。中位数如下，所有分段的转录校验一致。

| 指标 | Sherpa 原参数 | Voice CPU 参数 |
| --- | ---: | ---: |
| 识别后工作集 | 2,853 MiB | 2,000 MiB |
| 进程峰值工作集 | 3,077 MiB | 2,224 MiB |
| 识别后私有提交量 | 3,518 MiB | 2,393 MiB |
| 13 段 CPU 时间 | 41.61 秒 | 38.25 秒 |
| 连续解码耗时 | 11.74 秒 | 11.87 秒 |

这组输入省下约 853 MiB 工作集，CPU 时间减少约 8%，总解码多 0.13 秒。完全关闭 CPU 内存池虽能进一步降到约 1.1 GiB，但在另一组长短混合样音上让总解码从约 5 秒变成约 11 秒，因此保留内存池。

### 空闲释放与恢复

使用独立进程，公开语音样本或本机系统语音，不开麦、不外放，不连接真实聊天平台。显存按 Windows `GPU Process Memory` 的 `Dedicated Usage` 汇总指定子进程。分别测试两种模型，将 `idle_minutes` 设为 1，桌面与频道共用同一个适配器，识别或合成后等待定时器，再由另一使用方触发恢复。

| 后端 | 使用后的专用显存 | 空闲释放后 | 重新加载 |
| --- | ---: | ---: | ---: |
| Qwen3-ASR 1.7B，DirectML 编码、GGUF GPU 解码 | 2,666 MiB | 0 MiB | 约 2 秒 |
| Ming Tiny Q8GB，CUDA，开启 Flow 编译 | 8,798 MiB | 0 MiB | 约 31–37 秒 |

这里的 0 代表测试模型的子进程已退出。面板、工作进程、其他程序和系统驱动仍在运行。保持模型加载时，绝大多数显存仍是权重和推理缓存。模型没有量化到更低精度，也没有减少采样步数。

- 另用便携包的真实面板、VoiceCtl 和 Qwen3-ASR 0.6B INT8 在 CPU 上识别系统样音。将等待时间从 0 改为 1 分钟，约 60.4 秒后，原工作进程的工作集从 1,212 MiB 降到 80 MiB。再次转录含重载约 2 秒，文字一致，撤销恢复原值。模拟右 Alt 和音频硬件的实际 5 分钟计时测试在 300.01 秒自动停止并保留转录。
- Qwen 使用 4 段公开语音，每段重复 3 次，温度固定为 0。修改前后及定时恢复后转录一致。相同模型和填充下，子进程私有提交量约 3,682 → 3,205 MiB，线程 68 → 53，首遍推理时间没有稳定的大幅下降。
- 开启按读音复听时，同一个单段可复用已验证的 Qwen 编码器结果，复听仍按候选词重新解码，下一段重新编码。分段、填充或不认识的 SDK 走原编码路径。24 次强制复听对照的两遍转录校验一致，主进程发给独立环境的音频负载从 14,680,704 字节降到 5,505,240 字节。相同硬件交替进行的 16 对双遍推理中，编码调用从 32 次降到 16 次，双遍耗时中位数 130 → 117 ms。
- 复听词表测试使用匿名、读音容易重合的合成词，预热后取 3 轮中位数。49 条、69 字的候选匹配 10.4 → 1.7 ms，244 条、138 字为 110.5 → 14.1 ms。真实耗时取决于读音重合程度。用全矩阵参考算法核对了带权编辑距离和匹配位置。
- Ming 对参考音色嵌入和音频编码分别最多缓存 8 条，相同路径更新时替换旧版本，波形不再常驻。对已验证的后端省去用不到的中间输出。固定种子、同一份已加载模型下，4 对流式、2 对整句和 3 对混合音色合成逐包一致，流式速度基本持平。混合模式使用 Windows 合成参考音、温度 0、16 步，三组活动显存峰值分别少约 11 MiB。首次独立冷重载的两次自由风格输出分别为 3.28 秒与 3.44 秒。后续原版和优化版交叉复测及完整定时恢复未复现差异。无法承诺跨进程波形逐字节相同。
- 真实 Silero 和 Paraformer 在公开样音上的 902 次结果与基线一致。另用独立端口、合成参考音和离线接收端验证了 Omni、Breeze 的合成、转录、取消和对话链路。为控制同时加载的峰值，该次测试将 Omni 的 20 层 MoE 放在 CPU，并用 Breeze 的 CPU 模式，未更改应用默认值。未据此推断真实网络、麦克风或个人音色的表现。

## 没有采用的做法

- 缩短或关掉 DirectML 固定填充，只少用几十 MiB 显存，有的短句反而更慢，保留用户原设置。
- Paraformer 改成单线程能少用 CPU，但实测高分位帧耗时上升，个别帧超过 32 ms。保留双线程。
- 在 Ming 每句后强制清空 CUDA 缓存，样本中只能短暂释放 48 MiB，下一句又要重新分配。没有放入播放路径。Windows 写时复制映射也可能增加私有提交，未全局改动模型权重加载方式。
- 关闭 Ming 的 Flow 编译后，这台机器加载及预热仍耗时约 35 秒，常驻活动显存只减少约 29 MiB，预留显存增加，合成波形也有变化。保留原编译选择。
- 跳过 pypinyin 的字典副本每个进程约省 4 MiB，但会改变插件修改自定义字典时的共享行为。保持默认隔离，优化候选匹配本身。
- 不关闭多音字词组字典，不裁音频、不缩短录音上限，也不把积压的私人录音写到磁盘。

## 复测

在源码目录中使用同一 Python 环境，两个检出目录均可导入对应版本的 `voice`。不要并发跑两个重负载。工具逐个启动独立进程，输出 JSON 行。文件场景使用临时合成 WAV，设备和频道用内存替身。

```powershell
.\.venv\Scripts\python.exe -B tools/measure_resources.py --repeat 5 --seconds 180
.\.venv\Scripts\python.exe -B tools/measure_resources.py --source E:\Voice-baseline --repeat 5 --seconds 180
.\.venv\Scripts\python.exe -B tools/measure_resources.py --case live --case playback --seconds 3600 --repeat 3
```

第三条同样可以加 `--source`。以上命令不启动模型。要额外比较原始和调优后的 CPU 会话，提供已解压的公开 Qwen3-ASR 模型目录。以下命令会逐个加载本地模型，用系统语音生成内存样音，核对输出校验值。CUDA 和独立 GGUF 数据来自另行实测。

```powershell
.\.venv\Scripts\python.exe -B tools/measure_resources.py --qwen-cpu E:\Models\Qwen3-ASR-0.6B --seconds 300 --repeat 3
```

## 实现依据

- 复用 [OpenBLAS 线程设置](https://www.openmathlib.org/OpenBLAS/docs/runtime_variables/)和 [Qt 的 Windows 事件通知](https://doc.qt.io/qt-6/qwineventnotifier.html)，限定线程调整的作用范围。
- 通过 [Sherpa 2.0.4 的提供方配置](https://github.com/k2-fsa/sherpa-onnx/blob/v2.0.4/sherpa-onnx/csrc/session.cc)设置 [ONNX Runtime 的线程等待窗口](https://onnxruntime.ai/docs/performance/tune-performance/threading.html)，沿用已安装的推理库。
- 沿用 [SciPy 的多相重采样](https://github.com/scipy/scipy/blob/main/scipy/signal/_signaltools.py)，缓存有限个同规格滤波窗口。借鉴 [librosa 的音频分块](https://github.com/librosa/librosa/blob/main/docs/ioformats.rst)，在当前 PCM 管线上保留跨块相位与滤波边界。
- 对照 [Qwen3-ASR-GGUF](https://github.com/HaujetZhao/Qwen3-ASR-GGUF) 和 [faster-whisper 的编码结果复用](https://github.com/SYSTRAN/faster-whisper/blob/master/faster_whisper/transcribe.py)，只在一次复听决策内共享声学特征。参考 [RapidFuzz 的带状计算](https://github.com/rapidfuzz/RapidFuzz/blob/main/CHANGELOG.rst)，保留 Voice 的读音、声调和错字代价。
- 对照 [Sherpa 的流式解码](https://github.com/k2-fsa/sherpa-onnx/blob/v2.0.4/sherpa-onnx/csrc/online-recognizer-paraformer-impl.h) 和 [Ming 的语言模型实现](https://github.com/inclusionAI/Ming-3.0-tts/blob/main/ming_tiny/modeling_bailing_moe_v3.py)，分别减少重复提取预识别文字和无用的隐藏层输出。
- [llama.cpp 的空闲休眠](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md)和 [Handy 的重载耗时案例](https://github.com/cjpais/handy/issues/1841)说明了设置等待时间和测量恢复成本的重要性。Voice 在共享引擎处协调休眠、重试和恢复，只回收自己管理的模型。
