"""Recognize local speech model layouts. Search only the folder the user chose and its model folders."""
from pathlib import Path

from . import onnx_models
from .model_catalog import RECIPES


def _matches(folder, patterns):
    paths = {}
    for pattern in patterns:
        for item in folder.glob(pattern):
            if item.is_file():
                paths[item.resolve()] = None
    return sorted(paths)


def _programs(root, name):
    return _matches(root, (name, f"bin/{name}", f"*/{name}", f"runtime/*/{name}", f"runtime/*/bin/{name}"))


def _one(result, key, paths):
    if not paths:
        result["missing"].append(key)
    elif len(paths) == 1:
        result["options"][key] = str(paths[0])
    else:
        result["choices"][key] = [str(p) for p in paths]


def _layout(folder, group, options=None):
    return dict(group=group, directory=str(folder), options=options or {}, choices={}, missing=[])


def _server_layouts(root):
    modes = (
        ("tts.breeze", "breeze-server.exe", "*breeze*.gguf"),
        ("asr.omni_30b", "llama-server.exe", "*omni*.gguf"),
    )
    for group, binary, pattern in modes:
        programs = _programs(root, binary)
        weights = [p for p in _matches(root, (pattern, "models/" + pattern, "models/*/" + pattern))
                   if "mmproj" not in p.name.casefold()]
        if not programs and not weights:
            continue
        result = _layout(root, group)
        _one(result, "executable", programs)
        _one(result, "model", weights)
        if group == "tts.breeze":
            result["options"]["root"] = str(root)
            result["options"]["external"] = False
            # Reference voices are always chosen explicitly, never guessed from recordings.
        else:
            _one(result, "mmproj",
                 _matches(root, ("*mmproj*.gguf", "models/*mmproj*.gguf", "models/*/*mmproj*.gguf")))
        yield result


def _local_layouts(folder):
    files = {p.name.casefold() for p in folder.iterdir() if p.is_file()}
    if not files:
        return
    if any(f.startswith("qwen3_asr_encoder") for f in files) or any(f.startswith("qwen3_asr_llm") for f in files):
        spec = _layout(folder, "asr.qwen3_asr", dict(model=str(folder), backend="gguf"))
        for key, pattern in (("frontend", "qwen3_asr_encoder_frontend*.onnx"),
                             ("encoder", "qwen3_asr_encoder_backend*.onnx"),
                             ("decoder", "qwen3_asr_llm*.gguf")):
            _one(spec, key, _matches(folder, (pattern,)))
        yield spec
    if any(f.startswith("conv_frontend") for f in files) or (folder / "tokenizer/vocab.json").is_file():
        spec = _layout(folder, "asr.qwen3_asr", dict(model=str(folder), backend="onnx"))
        for key, stem in (("frontend", "conv_frontend"), ("encoder", "encoder"), ("decoder", "decoder")):
            _one(spec, key, _matches(folder, (stem + ".onnx", stem + ".int8.onnx")))
        spec["missing"].extend("tokenizer/" + name for name in ("vocab.json", "merges.txt", "tokenizer_config.json")
                               if not (folder / "tokenizer" / name).is_file())
        yield spec
    if "tokens.txt" not in files:
        return
    if any(name.startswith("joiner") for name in files):
        spec = _layout(folder, "asr.transducer", dict(model=str(folder)))
        for key in ("encoder", "decoder", "joiner"):
            paths = _matches(folder, (key + "*.onnx",))
            if len({p.name.removesuffix(".onnx").removesuffix(".int8") for p in paths}) == 1:
                paths = [next((p for p in paths if p.name.endswith(".int8.onnx")), paths[0])]
            _one(spec, key, paths)
        yield spec
    elif any(f.endswith(".onnx") for f in files) and (
        "model.onnx" in files or any(f.startswith("lexicon") or f.endswith(".onnx.json") for f in files)
    ):
        spec = _layout(folder, "tts.vits", dict(model=str(folder)))
        weights = _matches(folder, ("*.onnx",))
        candidates = []
        for item in weights:
            try:
                onnx_models.checked_file(item)
            except (FileNotFoundError, ValueError):
                continue
            candidates.append(item)
        _one(spec, "weights", candidates or weights)
        lexicons = _matches(folder, ("lexicon*.txt",))
        if not lexicons and (folder / "espeak-ng-data").is_dir():
            spec["options"]["data_dir"] = str(folder / "espeak-ng-data")
        else:
            _one(spec, "lexicon", lexicons)
        if folder.name == RECIPES["melo-zh-en"].bundle.directory or "new_heteronym.fst" in files:
            rules = [folder / (name + ".fst") for name in ("phone", "date", "number")]
            spec["options"]["rules"] = "\n".join(str(path) for path in rules if path.is_file())
        yield spec


def discover(root):
    root = Path(root).resolve()
    if not root.is_dir():
        raise ValueError("请指定一个已解压的模型目录。")
    layouts = list(_server_layouts(root))
    folders = [root]
    for parent in (root, root / "models"):
        if parent.is_dir():
            if parent != root:
                folders.append(parent)
            folders.extend(p for p in sorted(parent.iterdir())
                           if p.is_dir() and not p.is_symlink() and not p.is_junction() and not p.name.startswith("."))
    for folder in dict.fromkeys(folders):
        try:
            layouts.extend(_local_layouts(folder))
        except PermissionError:
            if folder == root:
                raise
    return layouts


def from_folder(group, folder, overrides, specs):
    path = Path(folder).resolve()
    if not path.is_dir():
        raise ValueError("请指定一个已解压的模型目录。")
    layouts = [c for c in discover(path) if c["group"] == group]
    direct = [c for c in layouts if c["directory"] == str(path)]
    if direct:
        layouts = direct
    if len(layouts) > 1:
        raise ValueError("发现多套模型，请用 detect 查看候选，再指定其中一个目录。")
    if not layouts:
        if specs.get("model", {}).get("type") == "directory" and group not in ("asr.omni_30b", "tts.breeze"):
            return {"model": str(path)}
        raise ValueError("无法识别目录结构，请使用 schema 查看参数并逐项指定。")
    layout = layouts[0]
    ambiguous = set(layout["choices"]).difference(overrides)
    if group == "tts.vits" and overrides.get("data_dir"):
        ambiguous.discard("lexicon")
    if ambiguous:
        raise ValueError("发现多个候选文件，请用 --option 明确指定 " + "、".join(sorted(ambiguous)))
    missing = set(layout["missing"]).difference(overrides)
    if group == "tts.vits" and overrides.get("data_dir"):
        missing.discard("lexicon")
    if missing:
        raise ValueError("模型目录中缺少 " + "、".join(sorted(missing)))
    return layout["options"]


def model_options(group, found, current, specs):
    """A detected model replaces only its own files. Keep the user's voice, vocabulary and tuning."""
    edits = dict(found)
    if group not in ("asr.qwen3_asr", "tts.vits", "asr.transducer"):
        return edits
    previous = current.get("model")
    same = previous and Path(previous) == Path(edits["model"])
    if same and edits.get("backend", "") == current.get("backend", ""):
        return edits
    for key in ("weights", "lexicon", "tokens", "encoder", "decoder", "frontend", "joiner", "rules", "data_dir",
                "speaker", "provider", "backend", "gguf_python"):
        if (key in ("gguf_python", "provider") and current.get("backend") == edits.get("backend") == "gguf"):
            continue
        if key in specs:
            edits.setdefault(key, specs[key]["default"])
    return edits
