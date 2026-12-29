# Voice Ming-3.0-tts-tiny Plugin

Voice Framework `voice.v1.tts` plugin (`ming-tiny`) for running **Ming-3.0-tts-tiny** (including quantized `Q8GB` CUDA checkpoints) in an isolated Python + PyTorch/CUDA environment while keeping Voice itself lightweight.

## Features

- Runs inference in a dedicated Python environment over loopback HTTP (`127.0.0.1`), with automatic process lifecycle management and clean VRAM release on unload/exit.
- Supports optional idle release with a compatible Voice host. Set `tts.ming-tiny idle_minutes=15` to release the managed process after 15 minutes without synthesis. The next utterance reloads the weights and warms the GPU, which may take tens of seconds. The default is 0. External servers keep their own lifecycle.
- Supports **Hybrid** mode (`prompt_latent` voice cloning + natural-language tone `instruction` + native 14 paralinguistic tags), pure **Paralinguistic/Clone** mode, and **Freeform** (`speaker_only`) mode.
- Declares its own modular TTS Skill (`tts_protocol()`, `tts_skill()`, and bundled `SKILL.md`) with free-form style directions (`direction_mode="free"`) and all 14 native Ming-3.0-tts-tiny paralinguistic tags (`[Breathing]`, `[Cough]`, `[Sigh]`, `[Laughter]`, `[Uhm]`, `[Surprise-ah]`, `[Surprise-oh]`, `[Dissatisfaction-hnn]`, `[Confirmation-en]`, `[Question-ei]`, `[Question-ah]`, `[Question-en]`, `[Question-oh]`, `[Question-huh]`) directly, with no cross-engine translation layer.
- Caches up to eight speaker embeddings and eight AudioVAE prompts. A change to a reference file's modification time invalidates its cached version. The server discards the source waveform after encoding.
- Uses native KV-cached streaming `AudioVAE` decoding with continuous 44.1 kHz → 24 kHz resampling and step-level cancellation.

## Installation

### Windows portable build

Run these commands from the extracted Voice folder. They install the bundled wheel offline and show the plugin configuration and native speech instructions. They do not start inference or change the selected voice.

```powershell
.\VoiceCtl.exe plugins install ming-tiny
.\VoiceCtl.exe schema tts.ming-tiny
.\VoiceCtl.exe tts-skill ming-tiny
```

Exit Voice from the tray and reopen it. Select `ming-tiny` under speech synthesis. To remove it, choose a different engine, exit Voice and run `.\VoiceCtl.exe plugins remove voice-ming-tiny`. Use `.\VoiceCtl.exe plugins rollback` to restore the previous plugin list.

### Source checkout

From the Voice repository root, install the plugin into the Voice Python environment.

```powershell
.\.venv\Scripts\python.exe -m pip install .\extensions\ming_tiny
.\.venv\Scripts\python.exe -B .\tools\check_plugin.py tts ming-tiny
```

## Configure inference

1. Supply your own model, compatible upstream `Ming-3.0-tts` source tree and separate Python interpreter with the required PyTorch/CUDA dependencies. The model and source directories can contain executable Python code. Only use trusted sources and check the model's license. Quantized models must provide a compatible `quant_runtime` loader.
2. In Voice Settings, set the model directory, upstream source directory and interpreter path. The managed server uses a local port (default 28096). The optional external mode connects to an existing trusted local server that receives synthesis text, style instructions, reference paths and transcripts. Voice leaves externally started servers running.
3. For hybrid or clone mode, provide a WAV recording you have permission to use and a matching transcript. Chinese and English references are independent. Freeform mode can be used without a transcript.
4. Load the engine and preview a short phrase. Check that the chosen reference and language match the intended result. Unload stops speech for this run. The default startup preference is preserved.

The plugin includes no weights, upstream source, reference audio or CUDA environment. The local server log is under `MingTiny` in the managed installation root, or under `%LOCALAPPDATA%\VoiceFramework\MingTiny` in legacy mode, separated by Voice profile. Inspect third-party diagnostics for private paths before sharing.

## Loading and retrying

During preload and manual loading, a compatible desktop shows the current stage and elapsed seconds. A managed CUDA server becomes ready after its warmup produces audio and finishes GPU work. Unload cancels the current start and releases the child. Loading again starts a new process. Repeating Load on a healthy, identical selection reuses it.

The first launch in a new cache directory can take over a minute. Compiled kernels survive unloading. Python imports, weights, reference processing and GPU warmup still run in each new process. The server log records stage durations. The client records the startup outcome and elapsed time including the health check. A cancelled start can leave compiled kernels available for retry, but only a completed warmup saves new tuning choices.

Managed installations default to `MingTiny/Cache` and respect explicit Torch and Triton cache locations. [Triton 3.3.1](https://github.com/triton-lang/triton/blob/v3.3.1/python/triton/runtime/autotuner.py) keeps [FLA tuning choices](https://github.com/fla-org/flash-linear-attention/issues/675) in process memory. When `TRITON_CACHE_DIR` is set, the plugin saves matching warmup keys and candidate indices there as JSON. This requires matching hardware, software, kernels and candidates. It stores no reference audio or prompts. Missing or unusable records fall back to ordinary tuning. Other Triton versions use their own behavior. The plugin respects `FLA_CACHE_RESULTS=0`.

## Streaming latency

Managed CUDA startup warms the selected mode, reference voice and style with a short greeting. Automatic language selection uses the Chinese greeting. Selecting English warms the English route. The reference paths, transcript and style travel through the private startup pipe.

The standard 44.1 kHz to 24 kHz stream uses a shared, read-only NumPy filter prepared on the first request. This avoids loading SciPy during the first phrase. External services with other input rates still use SciPy when conversion is needed.

The default CUDA setting of six steps starts with blocks of four and two steps. The [upstream upsampler](https://github.com/inclusionAI/Ming-3.0-tts/blob/main/ming_tiny/vae_modules.py) needs part of the second block before it can emit the first. With the default minimum length, playback can receive audio after six generated steps. Small refills then grow back to six steps. The client passes available HTTP data to the resampler immediately.

Smaller blocks cost extra decoder calls. If the first steps take longer than their audio duration, the server combines the opening audio with the next block and returns to six-step refills. Sustained GPU overload can still interrupt playback. The requested Flow sampling settings, reference voice and full audio duration stay the same. Numerical rounding can vary with block size. To use a fixed block size, select a positive value other than six. Zero still requests a complete utterance. CPU decoding keeps fixed blocks.
