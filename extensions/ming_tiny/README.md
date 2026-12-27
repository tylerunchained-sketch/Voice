# Voice Ming-3.0-tts-tiny Plugin

Voice Framework `voice.v1.tts` plugin (`ming-tiny`) for running **Ming-3.0-tts-tiny** (including quantized `Q8GB` CUDA checkpoints) in an isolated Python + PyTorch/CUDA environment while keeping Voice itself lightweight.

## Features

- Runs inference in a dedicated Python environment over loopback HTTP (`127.0.0.1`), with automatic process lifecycle management and clean VRAM release on unload/exit.
- Supports **Hybrid** mode (`prompt_latent` voice cloning + natural-language tone `instruction` + native 14 paralinguistic tags), pure **Paralinguistic/Clone** mode, and **Freeform** (`speaker_only`) mode.
- Declares its own modular TTS Skill (`tts_protocol()`, `tts_skill()`, and bundled `SKILL.md`) with free-form style directions (`direction_mode="free"`) and all 14 native Ming-3.0-tts-tiny paralinguistic tags (`[Breathing]`, `[Cough]`, `[Sigh]`, `[Laughter]`, `[Uhm]`, `[Surprise-ah]`, `[Surprise-oh]`, `[Dissatisfaction-hnn]`, `[Confirmation-en]`, `[Question-ei]`, `[Question-ah]`, `[Question-en]`, `[Question-oh]`, `[Question-huh]`) directly, with no cross-engine translation layer.
- Caches reference speaker embeddings and AudioVAE latents in memory and uses native KV-cached streaming `AudioVAE` decoding with continuous 44.1 kHz → 24 kHz resampling and step-level cancellation.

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

The plugin includes no weights, upstream source, reference audio or CUDA environment. The local server log is under `%LOCALAPPDATA%\VoiceFramework\MingTiny`, separated by Voice profile. Inspect third-party diagnostics for private paths before sharing.
