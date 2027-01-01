"""Reviewed Windows x64 distribution inputs. See docs/packaging.md for update instructions."""

PYTHON = ('3.15.2', 'd012f3aa29cf07436dae8aea1fec0fd195c2612a0b059b1f915ae0afb9ad1f62')

NODE = ('26.15.1', 'd2547f11d5f9b9d227c73ae32ce7c47ea9acfdf1fe77421268909c5e0c37de1e')

BUILD_WHEELS = {
    "setuptools-84.2.1-py3-none-any.whl":
        "ca140b45d5325a9478f880e351484f62fef15f336462e449ca0c03c873d589c2",
}

WHEELS = {
    "anyio-4.16.0-py3-none-any.whl":
        "c66ae634e0b8228396b801741beb3294326d4b6102f7bba4041c0dfb58c29026",
    "certifi-2026.11.20-py3-none-any.whl":
        "7422df25243767b9877031a2248cb14d09ddac9beee846f4cef3d5c9191d488f",
    "cffi-2.1.1-cp315-cp315-win_amd64.whl":
        "e6e8cff14d6fb0be70a09c0bdc58096f501952d04624ebf867e0e56da2df8960",
    "comtypes-1.5.0-py3-none-any.whl":
        "c648ed3b243b1eb3b7cb893a873d1b35104ca1c8922061f4b1efafeb255bacb5",
    "h11-0.16.0-py3-none-any.whl":
        "63cf8bbe7522de3bf65932fda1d9c2772064ffb3dae62d55932da54b31cb6c86",
    "httpcore-1.0.9-py3-none-any.whl":
        "2d400746a40668fc9dec9810239072b40b4484b640a8c38fd654a024c7a1bf55",
    "httpx-0.29.0-py3-none-any.whl":
        "6734dcf742ced6e8018e45d3f9f7728975b6b3e1085a24f3e2c056069d858bd1",
    "idna-3.22-py3-none-any.whl":
        "31a31af1332d71003834bba75d6ace36b5c68932a27e803d745d3fb0e78988e4",
    "numpy-2.5.5-cp315-cp315-win_amd64.whl":
        "ae9cfe4e985139c5f2db69d4310de7348bd0abc02cfdc06991c4419065f6fdca",
    "opencc_python_reimplemented-0.1.7-py2.py3-none-any.whl":
        "41b3b92943c7bed291f448e9c7fad4b577c8c2eae30fcfe5a74edf8818493aa6",
    "psutil-7.2.2-cp37-abi3-win_amd64.whl":
        "eb7e81434c8d223ec4a219b5fc1c47d0417b12be7ea866e24fb5ad6e84b3d988",
    "pycparser-3.12-py3-none-any.whl":
        "a076f3f489b39b43ed13563a1dafe42447445bec2e294154ec5c57fcdda4c85e",
    "pypinyin-0.56.0-py2.py3-none-any.whl":
        "6b7d286e06e362ad8a099112e0b53ab0159fb9e6239940f50b27b2873eba24fa",
    "pyside6_essentials-6.12.1-cp310-abi3-win_amd64.whl":
        "b5b31abbf2d5c64e8b756d81b198744ef62b0a3c47f0e33ca87523fdd369a9ea",
    "pywin32-312-cp315-cp315-win_amd64.whl":
        "c2f03a0f73f804a13c2735b99392b0cd426bb4f2c4d0178e5ac966a0f21618d5",
    "scipy-1.18.1-cp315-cp315-win_amd64.whl":
        "92c14f5bdbfb6216315ce33e78080474082de8b3830122ba97809bfbe65f75c0",
    "segno-1.6.6-py3-none-any.whl":
        "28c7d081ed0cf935e0411293a465efd4d500704072cdb039778a2ab8736190c7",
    "sherpa_onnx-2.0.4-cp315-cp315-win_amd64.whl":
        "94c736abfe28d33497916e24a3dc8695b053a0b7a285cfd704c2d9ec60e72f85",
    "sherpa_onnx_core-2.0.4-py3-none-win_amd64.whl":
        "c4ae7a06bedc35b52f1278c2dbddd5d33758ae0573a11357bcf87577c8502574",
    "shiboken6-6.12.1-cp310-abi3-win_amd64.whl":
        "2f1946526681a6b18c5cb9bc3dd40c30d1eb1e074d5ae092ab05ecdd9b50b8ff",
    "sounddevice-0.5.6-py3-none-win_amd64.whl":
        "7f4162f514f007b0bf25a3ccfed3f1705bc2ec311888a90232729eec4f57a4f4",
    "uv-0.14.0-py3-none-win_amd64.whl":
        "bf2aa77b0798ddc74520593c4a89f37deca603761eec08a792587a934f42ecb3",
    "websockets-17.4-cp315-cp315-win_amd64.whl":
        "8b45d40f07081b377f0b837ddbfba4a9ab4a89a7b569d3c095436564e767a27b",
}

NOTICES = {
    "pinyin-data.txt": (
        "https://raw.githubusercontent.com/mozillazg/pinyin-data/5294a278fbb187bd8fe966b7e83151e0416f22b3/LICENSE",
        "9c048697be2502a16e8bcb282d5d465a07295b2def0ffb05a269c5d39dbe1586",
    ),
    "phrase-pinyin-data.txt": (
        "https://raw.githubusercontent.com/mozillazg/phrase-pinyin-data/99b9fa87503f6598c94dd7c083c170b71675410b/LICENSE",
        "89ac55df747e4776088c3e77531ef61b973a1a59dd8e6a4548a58996da9a4f70",
    ),
    "Davey.txt": (
        "https://raw.githubusercontent.com/Snazzah/davey/a1e2e741bea06bc3b7167a5c3792844b8975993c/LICENSE",
        "90760006b6e6c76a67476de39bee25e42e584679eac5d608765355d5d54e8afa",
    ),
    "GPL-3.0.txt": (
        "https://raw.githubusercontent.com/qt/qtbase/v6.12.1/LICENSES/GPL-3.0-only.txt",
        "8ceb4b9ee5adedde47b31e975c1d90c73ad27b6b165a1dcd80c7c545eb65b903",
    ),
    "LGPL-3.0.txt": (
        "https://raw.githubusercontent.com/qt/qtbase/v6.12.1/LICENSES/LGPL-3.0-only.txt",
        "da7eabb7bafdf7d3ae5e9f223aa5bdc1eece45ac569dc21b3b037520b4464768",
    ),
    "ONNXRuntime-license.txt": (
        "https://raw.githubusercontent.com/microsoft/onnxruntime/v1.28.2/LICENSE",
        "2f07c72751aed99790b8a4869cf2311df85a860b22ded05fa22803587a48922c",
    ),
    "ONNXRuntime-notices.txt": (
        "https://raw.githubusercontent.com/microsoft/onnxruntime/v1.28.2/ThirdPartyNotices.txt",
        "0e07b95f3a8d6230037707c5c4a2b554d12c4cb67369669ac255635528ffcee2",
    ),
    "Opus.txt": (
        "https://raw.githubusercontent.com/xiph/opus/v1.3.1/COPYING",
        "8338ce8d922bb4416ce3dd1e5680173332435e3f0755007ac7801ccd674fe682",
    ),
    "PortAudio-license.txt": (
        "https://raw.githubusercontent.com/PortAudio/portaudio/v19.7.0/LICENSE.txt",
        "ec52a1952d701f94e5135719a47376da4ee0b4a0201f1cafb49f61db6480ac3d",
    ),
    "Sapphire.txt": (
        "https://raw.githubusercontent.com/sapphiredev/utilities/36268acb83cc613e06836f6ebbdafeeba99c2365/LICENSE.md",
        "9a022e629657a7e9753e631ac112bb4260e71267b9ccff1fa72240eb167e2eeb",
    ),
    "Sherpa-ONNX.txt": (
        "https://raw.githubusercontent.com/k2-fsa/sherpa-onnx/v2.0.4/LICENSE",
        "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30",
    ),
}

QT_SOURCES = {
    "pyside-setup-everywhere-src-6.12.1.tar.xz": (
        "https://download.qt.io/official_releases/QtForPython/pyside6/PySide6-6.12.1-src/pyside-setup-everywhere-src-6.12.1.tar.xz",
        "0aa1cc6fccad1a3d326c01a793597d2c7cc9c81a9da2c2dd37e5d0bab04f2300",
    ),
    "qtbase-everywhere-src-6.12.1.tar.xz": (
        "https://download.qt.io/official_releases/qt/6.12/6.12.1/submodules/qtbase-everywhere-src-6.12.1.tar.xz",
        "cd837bb9fd631e20439a04eaa0c2f252f19ad92fdf5adf10229d0fbc2fab2d53",
    ),
    "qtimageformats-everywhere-src-6.12.1.tar.xz": (
        "https://download.qt.io/official_releases/qt/6.12/6.12.1/submodules/qtimageformats-everywhere-src-6.12.1.tar.xz",
        "20a40732228cf0734c5b2335d4a816c1cab97dcdcc6d13073c0b1065e1c6c608",
    ),
    "qtsvg-everywhere-src-6.12.1.tar.xz": (
        "https://download.qt.io/official_releases/qt/6.12/6.12.1/submodules/qtsvg-everywhere-src-6.12.1.tar.xz",
        "6a7157a9a0556a129ae6582c7fbe57a0d6c0b83083cfcbd38d5d4a93b30c46e1",
    ),
}


# Only application modules and documentation listed here enter a portable release.
# Private local experiments, profiles and auxiliary files stay out of the archive.
APPLICATION = (
    "qq",
    "__init__", "__main__", "addons", "afterimage_ui", "agent_protocol", "agents", "asr_chunks", "asr_skill", "asr_terms", "attachments", "audio", "audio_frontend",
    "background", "barge_evidence", "breeze", "breeze_client", "breeze_protocol", "breeze_ws", "capture", "channel",
    "config_store", "configuration", "control", "controller", "conversation", "desktop", "dictation", "dictation_log", "dictation_text", "dictation_ui", "discord", "discord_settings", "channel_settings", "channel_api", "voice_messages", "lifecycle",
    "engines", "environment", "extension_host", "hotkeys", "local_asr", "model_catalog", "model_discovery", "model_guide", "model_idle", "model_source", "model_ui", "models", "onboarding", "onnx_models", "output", "playback", "plugins",
    "preferences", "probe", "qwen_asr", "qwen_hybrid", "runtime", "service", "session_ui", "settings_cli", "speech_pacing", "stretch", "t3_activity", "t3_integration",
    "qq_credentials", "qq_setup", "qq_setup_ui",
    "t3_replies", "text_input", "tts_http", "tts_plugin", "tts_skill", "tts_skill_ui", "upgrade", "upgrade_ui", "voice_protocol", "widgets", "windows", "win_process", "worker",
)
SKILLS = ("breeze/SKILL.md", "omni_30b/SKILL.md")
ENGINE_CONFIGS = ("qwen_cpu.conf",)
BRIDGE = ("package.json", "package-lock.json", "audio.cjs", "media.cjs", "bridge.cjs", "text.cjs",
          "qq.cjs")
DOCUMENTATION = ("packaging.md", "plugins.md", "discord.md", "channels.md", "channel-media.md", "channel-companion.md", "dictation-text.md", "engines.md",
                 "qq.md", "performance.md",
                 "agents.md", "roadmap.md", "release.md", "settings.md", "agent-quickstart.md",
                 "companion.md", "companion-books.md", "companion-memory.md", "companion-solitude.md",
                 "qq-setup.md",
                 "tts-skills/ming-tiny-SKILL.md", "tts-plugin.md", "tts-kokoro.json")
BRIDGE += ("qq_setup.cjs",)

# Shipped, never loaded or installed by a clean Voice runtime.
MING_TINY_FILES = ("__init__.py", "client.py", "protocol.py", "server.py", "tuning.py", "SKILL.md")

EXTENSION_WHEELS = {'pillow-12.3.0-cp315-cp315-win_amd64.whl': 'fa4ecea169a355be7a3ade2c783e2ed12f0e40d2c5621cda8b3297faf7fbb9f5',
 'pypdfium2-5.15.2-py3-none-win_amd64.whl': '74d1bace34fb01c660d0b64344d5a4b7d276942b7c6623c88ab59ea21c5acfbd',
 'tzdata-2026.6-py2.py3-none-any.whl': '0a10eec6e13ef16b627fabed9a5f2ba61a62b1c67f327305f4e7e412a70b4aec'}
COMPANION_FILES = (
    "__init__.py", "adaptive_browser.py", "afterimage.py", "books/__init__.py", "books/extract.py",
    "books/files.py", "books/quotes.py", "books/state.py", "browser_text.mjs",
    "browser_text.py", "channel_ids.py", "clock.py", "computer.py", "daily_browser.py", "daily_controls.py", "daily_output.py", "daily_view.py",
    "edge_chat.mjs", "edge_reader.mjs", "edge_rednote.mjs", "edge_session.mjs",
    "management.py", "memory/__init__.py", "memory/closing.py", "memory/continuity.py",
    "memory/fact_evidence.py", "memory/fact_jobs.py", "memory/fact_store.py", "memory/facts.py", "profile_admin.py",
    "memory/daily_memory.py", "memory/interface.py", "memory/project_pulse.py", "memory/quotes.py", "memory/recollections.py",
    "memory/review.py", "memory/storage.py", "memory/topic_match.py", "panel.py",
    "public.py", "public_edge.mjs", "public_reader.py", "reader_engine.mjs",
    "reminders.py", "runtime.py", "settings.py", "solitude/__init__.py",
    "solitude/_block.py", "solitude/_contact.py", "solitude/_delivery.py", "solitude/_history.py",
    "solitude/_journal.py", "solitude/_text.py", "solitude/_topic.py", "solitude/_turn.py",
    "solitude_browser.py", "source_tool.py", "turn_journal.py", "view.py",
    "web_sources.py", "workspace.py",
)
