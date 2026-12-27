"""Public download recipes. Neither installation nor discovery contacts a server."""
from dataclasses import dataclass
import os
from pathlib import Path

from . import model_source
from .model_source import Asset, Bundle


@dataclass(frozen=True)
class Recipe:
    group: str
    title: str
    languages: tuple[str, ...]
    details: str
    bundle: Bundle
    aliases: tuple[str, ...] = ()

    def describe(self):
        files = [self.bundle.archive]
        if self.bundle.lexicon:
            files.append(self.bundle.lexicon)
        return dict(group=self.group, title=self.title, aliases=self.aliases, languages=self.languages, details=self.details,
                    directory=self.bundle.directory, download_bytes=sum(a.size for a in files),
                    installed_bytes=sum(self.bundle.files.values()) + (files[1].size if len(files) > 1 else 0),
                    assets=[dict(url=a.url, sha256=a.digest, size=a.size) for a in files])


def library():
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "VoiceFramework" / "Models"


_BASE = "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
_VITS = "https://k2-fsa.github.io/sherpa/onnx/tts/pretrained_models/vits.html"
_MELO = "vits-melo-tts-zh_en"
_PIPER = "vits-piper-en_US-lessac-medium"
_ZIPFORMER = "sherpa-onnx-zipformer-small-en-2023-06-26"

RECIPES = {
    "qwen3-asr": Recipe("asr.qwen3_asr", "Qwen3-ASR 0.6B INT8", ("zh", "en", "multilingual"),
                         "https://huggingface.co/Qwen/Qwen3-ASR-0.6B", model_source.qwen(),
                         ("Qwen3-ASR 0.6B", "Qwen/Qwen3-ASR-0.6B")),
    "melo-zh-en": Recipe("tts.vits", "MeloTTS 中英双语", ("zh", "en"), _VITS, Bundle(
        _MELO, Asset(_BASE + f"tts-models/{_MELO}.tar.bz2", 167006755,
                     "e58351ed7149f290a54534538badd4077cdbe6fddc964b24d0bee870415d1514"),
        {"model.onnx": 170429550, "tokens.txt": 655, "lexicon.txt": 6837671, "LICENSE": 1053,
         "README.md": 257, "date.fst": 59154, "number.fst": 64482, "phone.fst": 88630,
         "new_heteronym.fst": 21974}), ("MeloTTS", "MeloTTS zh-en")),
    "piper-en": Recipe("tts.vits", "Piper Lessac Medium", ("en",),
                       "https://huggingface.co/rhasspy/piper-voices/blob/main/en/en_US/lessac/medium/MODEL_CARD", Bundle(
        _PIPER, Asset(_BASE + f"tts-models/{_PIPER}.tar.bz2", 67230653,
                      "9e3febfacf0abf4270172d2958bcec246032b7e88efc2720840cc80c93de334e"),
        {"en_US-lessac-medium.onnx": 63149198, "en_US-lessac-medium.onnx.json": 4885,
         "tokens.txt": 921, "MODEL_CARD": 351},
        Asset(_BASE + "tts-models/lexicon-en-us.txt", 6305773,
              "8b67ae549a465eee78f92ecb74644ad90c3c58ce65f19c68baf85878a10ef73a")),
        ("Piper", "Piper en_US-lessac-medium")),
    "zipformer-en": Recipe("asr.transducer", "Zipformer Small INT8", ("en",),
                           "https://k2-fsa.github.io/sherpa/onnx/pretrained_models/offline-transducer/"
                           "zipformer-transducer-models.html", Bundle(
        _ZIPFORMER, Asset(_BASE + f"asr-models/{_ZIPFORMER}.tar.bz2", 112232184,
                          "c8bff1091c26c49731cddbcd60ef18061142ea11523df1b73bf1b14451b9c15e"),
        {"tokens.txt": 5048, "README.md": 212,
         "encoder-epoch-99-avg-1.int8.onnx": 26015366, "decoder-epoch-99-avg-1.int8.onnx": 1307236,
         "joiner-epoch-99-avg-1.int8.onnx": 259335}), ("Zipformer", "Zipformer Small")),
}
