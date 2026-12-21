"""Opt-in installation of pinned speech models into a new directory."""
from dataclasses import dataclass
import hashlib
from http.client import HTTPException
import os
from pathlib import Path
import re
from ssl import SSLError
import tarfile
from tempfile import TemporaryDirectory
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener


MODEL_DIR = "sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25"
URL = f"https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/{MODEL_DIR}.tar.bz2"
# https://api.github.com/repos/k2-fsa/sherpa-onnx/releases/assets/390698077
SHA256 = "393f8a14e2f5fb96746aaab342997a40641001fbd5bf9592a080a8329178ee96"
SIZE = 878_702_423
_FILES = {
    "conv_frontend.onnx": 44_148_281,
    "encoder.int8.onnx": 182_491_662,
    "decoder.int8.onnx": 755_914_231,
    "tokenizer/vocab.json": 2_776_833,
    "tokenizer/merges.txt": 1_671_853,
    "tokenizer/tokenizer_config.json": 12_487,
    "README.md": 328,
}
_CHUNK = 512 * 1024


@dataclass(frozen=True)
class Asset:
    url: str
    size: int
    digest: str


@dataclass(frozen=True)
class Bundle:
    directory: str
    archive: Asset
    files: dict[str, int]
    lexicon: Asset | None = None


def qwen():
    return Bundle(MODEL_DIR, Asset(URL, SIZE, SHA256), _FILES)


class Cancelled(Exception):
    """The caller cancelled before the model directory was made visible."""


class _Progress:
    def __init__(self, callback, cancelled):
        self.callback = callback
        self.cancelled = cancelled
        self.stage = ""
        self.next_update = 0.0

    def check(self):
        if self.cancelled():
            raise Cancelled("已取消准备模型")

    def update(self, stage, done, total):
        self.check()
        now = time.monotonic()
        if stage != self.stage or done == total or now >= self.next_update:
            self.stage = stage
            self.next_update = now + 0.1
            self.callback(stage, done, total)
            self.check()


def _download(stream, status, asset):
    # A new public-only opener has no auth handlers, proxy credentials or cookie jar.
    opener = build_opener(ProxyHandler({}))
    for attempt in range(3):
        start = stream.tell()
        if attempt:
            status.update("正在重新连接", start, asset.size)
            for _ in range(5 * attempt):
                status.check()
                time.sleep(0.1)
        status.update("正在下载模型", start, asset.size)
        headers = {"User-Agent": "Voice", "Accept-Encoding": "identity"}
        if start:
            headers["Range"] = f"bytes={start}-"
        try:
            with opener.open(Request(asset.url, headers=headers), timeout=8) as response:
                if response.status == 206:
                    interval = response.headers.get("Content-Range", "")
                    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", interval)
                    if not match or tuple(map(int, match.groups())) != (start, asset.size - 1, asset.size):
                        raise ValueError("模型下载续传位置不匹配，请重试或导入本地压缩包。")
                elif response.status == 200:
                    # Some mirrors ignore a Range request and restart at byte zero.
                    if start:
                        stream.seek(0)
                        stream.truncate()
                        status.update("正在重新下载模型", 0, asset.size)
                else:
                    raise OSError("模型下载响应异常，请重试或导入本地压缩包。")
                while data := response.read1(_CHUNK):
                    if stream.tell() + len(data) > asset.size:
                        raise ValueError("模型压缩包大小不符，请检查下载来源。")
                    stream.write(data)
                    status.update("正在下载模型", stream.tell(), asset.size)
                if stream.tell() == asset.size:
                    return
        except HTTPError as error:
            error.close()
            status.check()
            if error.code not in (408, 429, 500, 502, 503, 504):
                raise OSError(f"无法下载模型（HTTP {error.code}），可改用本地压缩包。") from None
        except (URLError, HTTPException, ConnectionError, TimeoutError, SSLError):
            status.check()
    raise OSError("模型下载中断，请检查网络后重试，或导入本地压缩包。")


def _verify(stream, status, asset):
    status.update("正在校验模型", 0, asset.size)
    if stream.seek(0, os.SEEK_END) != asset.size:
        raise ValueError(f"压缩包大小不符，请选择完整的 {asset.url.rsplit('/', 1)[-1]}。")
    stream.seek(0)
    digest = hashlib.sha256()
    while data := stream.read(_CHUNK):
        digest.update(data)
        status.update("正在校验模型", stream.tell(), asset.size)
    if digest.hexdigest() != asset.digest:
        raise ValueError("模型压缩包的 SHA-256 校验未通过，请核对版本或重新下载。")
    stream.seek(0)


def _extract(stream, folder, status, bundle):
    required = {f"{bundle.directory}/{name}": name for name in bundle.files}
    total = sum(bundle.files.values())
    done = 0
    seen = set()
    status.update("正在解压模型", done, total)
    with tarfile.open(fileobj=stream, mode="r|bz2", bufsize=_CHUNK) as tar:
        for item in tar:
            status.check()
            name = required.get(item.name)
            if not name:
                continue
            if name in seen or not item.isfile() or item.size != bundle.files[name]:
                raise ValueError(f"模型压缩包中的 {name} 与发行记录不符。")
            # The output path comes from our fixed list, never from archive paths or links.
            path = folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(item) as source, path.open("xb") as output:
                while data := source.read(_CHUNK):
                    output.write(data)
                    done += len(data)
                    status.update("正在解压模型", done, total)
            seen.add(name)
    if seen != bundle.files.keys() or done != total:
        raise ValueError("模型压缩包不完整，请重新下载。")


def install(parent: Path, *, archive: Path | None = None, bundle: Bundle | None = None, lexicon=None,
            progress=lambda stage, completed, total: None, cancelled=lambda: False) -> Path:
    """Install into a new child of parent. Supplying an archive never uses the network."""
    bundle = bundle or qwen()
    status = _Progress(progress, cancelled)
    status.check()
    parent = Path(parent).absolute()
    target = parent / bundle.directory
    if os.path.lexists(target):
        raise FileExistsError(f"{bundle.directory} 已存在，请直接选择该目录，或选择其他安装位置。")

    # Keep the staging area on the destination volume. Even a new parent directory
    # is created only after successful verification and extraction.
    existing = parent
    while not existing.exists() and existing.parent != existing:
        existing = existing.parent
    with TemporaryDirectory(prefix=".voice-model-", dir=existing) as temp:
        work = Path(temp)
        model = work / "model"
        if archive is None:
            source = (work / "download").open("x+b")
        else:
            source = Path(archive).open("rb")
        with source:
            if archive is None:
                _download(source, status, bundle.archive)
            _verify(source, status, bundle.archive)
            _extract(source, model, status, bundle)
        if bundle.lexicon:
            if archive is not None and not lexicon:
                lexicon = Path(archive).with_name(bundle.lexicon.url.rsplit("/", 1)[-1])
            if lexicon and not Path(lexicon).is_file():
                raise ValueError("缺少英语词典，请把 lexicon-en-us.txt 放在压缩包旁或指定词典文件。")
            with (model / "lexicon.txt").open("x+b") as output:
                if lexicon:
                    with Path(lexicon).open("rb") as source:
                        _verify(source, status, bundle.lexicon)
                        while data := source.read(_CHUNK):
                            status.check()
                            output.write(data)
                else:
                    _download(output, status, bundle.lexicon)
                _verify(output, status, bundle.lexicon)
        status.check()
        parent.mkdir(parents=True, exist_ok=True)
        if os.path.lexists(target):
            raise FileExistsError("目标模型目录已由其他任务创建，请直接选择该目录。")
        # Windows rename is atomic and fails if the destination appears concurrently.
        model.rename(target)
    return target
