"""Offline VITS voices and transducer recognizers using Voice's existing sherpa-onnx runtime."""
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory


def checked_file(path):
    path = Path(path)
    if not path.is_file() or not path.stat().st_size:
        raise FileNotFoundError(f"缺少完整文件 {path.name}，请检查模型目录。")
    if path.suffix.casefold() in (".onnx", ".gguf"):
        with path.open("rb") as file:
            if file.read(48).lstrip().startswith(b"version https://git-lfs.github.com/spec/"):
                raise ValueError(f"{path.name} 只有 Git LFS 指针，请下载实际权重。")
    return str(path.resolve())


def _alias(path):
    if path.isascii() and "," not in path:
        return path
    if os.name == "nt":
        import win32api
        try:
            short = win32api.GetShortPathName(path)
            if short.isascii() and "," not in short:
                return short
        except (OSError, win32api.error):
            pass
    try:
        relative = os.path.relpath(path)
        if relative.isascii() and "," not in relative:
            return relative
    except ValueError:
        pass
    return ""


@contextmanager
def _rule_paths(paths):
    # Kaldi's FST reader uses narrow Windows filenames and a comma-delimited
    # path list. Only tiny text-normalization rules need an alias, not weights.
    if not paths or all(_alias(p) for p in paths):
        yield ",".join(_alias(p) for p in paths)
        return
    with TemporaryDirectory(prefix="voice-fst-") as folder:
        aliases = []
        for i, path in enumerate(paths):
            target = Path(folder) / f"{i}.fst"
            shutil.copyfile(path, target)
            alias = _alias(str(target))
            if not alias:
                raise OSError("系统临时目录无法提供发音规则所需的路径，请指定不含逗号的英文临时目录。")
            aliases.append(alias)
        yield ",".join(aliases)


def _pick(options, key, fallback):
    return checked_file(options.get(key) or fallback)


def _weights(folder, options, component):
    """Prefer the int8 version of the same file. Never mix two unrelated exports."""
    if options.get(component):
        return checked_file(options[component])
    candidates = sorted(folder.glob(component + "*.onnx"))
    stems = {p.name.removesuffix(".onnx").removesuffix(".int8") for p in candidates}
    if len(stems) != 1:
        raise ValueError(f"无法确定 {component}，请单独指定对应的 ONNX 文件。")
    return checked_file(next((p for p in candidates if p.name.endswith(".int8.onnx")), candidates[0]))


def resolve(options, *, speech):
    """Resolve filenames without loading model libraries, for setup, diagnostics and runtime alike."""
    folder = Path(options.get("model") or ".")
    if not options.get("model") or not folder.is_dir():
        raise ValueError("请选择解压后的模型目录。")
    files = dict(tokens=_pick(options, "tokens", folder / "tokens.txt"))
    if not speech:
        for component in ("encoder", "decoder", "joiner"):
            files[component] = _weights(folder, options, component)
        return files
    weights = options.get("weights")
    if not weights:
        weights = folder / "model.onnx"
        if not weights.is_file():
            files_found = list(folder.glob("*.onnx"))
            if len(files_found) != 1:
                raise ValueError("请指定 VITS 的 ONNX 权重文件。")
            weights = files_found[0]
    files["model"] = checked_file(weights)
    lexicon = options.get("lexicon")
    if not lexicon:
        lexicon = next((f for f in (folder / "lexicon.txt", folder / "lexicon-en-us.txt") if f.is_file()), None)
    if lexicon:
        files["lexicon"] = checked_file(lexicon)
    data = options.get("data_dir")
    if data:
        if not Path(data).is_dir():
            raise ValueError("请选择有效的语音数据目录。")
        files["data_dir"] = str(Path(data).resolve())
    if not (data or lexicon):
        raise ValueError("缺少发音词典。请选择 lexicon.txt 或设置此模型需要的语音数据目录。")
    return files


def _common():
    return [
        dict(key="model", type="directory", label="模型目录"),
        dict(key="tokens", type="file", label="符号表（留空自动查找 tokens.txt）"),
        dict(key="threads", type="int", label="CPU 线程数", default=2, min=1, max=256),
        dict(key="provider", label="推理设备", default="cpu"),
    ]


class _Model:
    supports_idle_release = True
    model = None

    def configure(self, options):
        self.options = dict(options)
        self.runtime = dict(num_threads=options.get("threads", 2), provider=options.get("provider") or "cpu")

    def close(self):
        self.model = None


class Transducer(_Model):
    @staticmethod
    def asr_protocol():
        from .asr_skill import ASRProtocol

        return ASRProtocol(
            engine="transducer",
            label="Zipformer · Transducer",
            produces_cues=False,
            chunk_seconds=25,
            context_note=(
                "语音经由 Zipformer（Transducer）转译为纯文本，不附带语气或情绪标签；"
                "口语转译可能存在误识别或缺少标点，结合上下文自然理解即可。"
                "若文本中出现方括号等符号，属于正文内容而非语气标注。"
            ),
        )

    @staticmethod
    def fields():
        return [
            *_common(),
            *(dict(key=key, type="file", label=f"{key} ONNX（留空自动查找）")
              for key in ("encoder", "decoder", "joiner")),
        ]

    def start(self):
        from sherpa_onnx import OfflineRecognizer

        files = resolve(self.options, speech=False)
        self.model = OfflineRecognizer.from_transducer(**files, **self.runtime)

    def transcribe_chunk(self, pcm, context):
        from .audio import floats

        stream = self.model.create_stream()
        stream.accept_waveform(16000, floats(pcm))
        self.model.decode_stream(stream)
        text = stream.result.text.strip()
        return [("", text)] if text else []

    def transcribe(self, wav):
        from .asr_chunks import format_segments, split_pcm_chunks
        from .audio import read_wav

        return format_segments([s for chunk in split_pcm_chunks(read_wav(wav), sample_width=2)
                                for s in self.transcribe_chunk(chunk, "")], include_cues=False)


class Vits(_Model):
    @staticmethod
    def tts_protocol():
        from .tts_skill import TTSProtocol

        return TTSProtocol(engine="vits", label="VITS · MeloTTS / Piper", direction_mode="none")

    @staticmethod
    def fields():
        return [
            *_common(),
            dict(key="weights", type="file", label="ONNX 权重（留空自动查找）"),
            dict(key="lexicon", type="file", label="发音词典（留空自动查找）"),
            dict(key="data_dir", type="directory", label="语音数据目录（可选）"),
            dict(key="rules", type="text", label="数字、日期等文本规则（可选，每行一份 FST 文件）"),
            dict(key="speaker", type="int", label="说话人编号", default=0, min=0, max=2147483647),
            dict(key="noise_scale", type="float", label="声音变化", default=.667, min=0, max=10),
            dict(key="noise_scale_w", type="float", label="时长变化", default=.8, min=0, max=10),
            dict(key="length_scale", type="float", label="时长系数", default=1, min=.01, max=10),
        ]

    def start(self):
        import sherpa_onnx as sherpa

        opts = self.options
        files = resolve(opts, speech=True)
        rules = [checked_file(line.strip()) for line in opts.get("rules", "").splitlines() if line.strip()]
        vits = sherpa.OfflineTtsVitsModelConfig(
            **files, **{k: opts[k] for k in ("noise_scale", "noise_scale_w", "length_scale") if k in opts})
        with _rule_paths(rules) as paths:
            config = sherpa.OfflineTtsConfig(model=sherpa.OfflineTtsModelConfig(vits=vits, **self.runtime),
                                             rule_fsts=paths)
            if not config.validate():
                raise ValueError("请检查 VITS 模型、发音词典与符号表。")
            self.model = sherpa.OfflineTts(config)
        self.speaker = opts.get("speaker", 0)
        if not 0 <= self.speaker < self.model.num_speakers:
            raise ValueError(f"此模型的说话人编号为 0 至 {self.model.num_speakers - 1}。")

    def synthesize(self, text, *, volume=100, rate=0):
        import numpy as np
        from .audio import pcm16, wav_bytes

        result = self.model.generate(text, sid=self.speaker, speed=2 ** (rate / 10))
        audio = np.asarray(result.samples, dtype=np.float32)
        if not audio.size or not np.isfinite(audio).all() or not np.any(audio):
            raise ValueError("没有生成有效音频，请检查文字语言与所选音色。")
        return wav_bytes(pcm16(audio * (volume / 100)), result.sample_rate)
