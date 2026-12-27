"""Discover, verify, then select a model. A failed probe never changes the user's selection."""
import asyncio
from pathlib import Path
import sys

from . import configuration, model_source, plugins
from .control import transact
from .model_catalog import RECIPES, library
from .model_discovery import discover, from_folder, model_options
from .probe import isolated


def add_commands(commands):
    guide = commands.add_parser("guide", help="按 ASR / TTS 名称或目录生成接入计划，不联网、不写入")
    for kind in ("asr", "tts"):
        guide.add_argument(f"--{kind}", metavar="NAME", help=f"{kind.upper()} 模型或引擎名称")
        guide.add_argument(f"--{kind}-dir", type=Path, metavar="DIR", help=f"已有的 {kind.upper()} 模型目录")
    commands.add_parser("catalog", help="查看已安装的语音引擎、可下载模型和首次接入说明")
    detect = commands.add_parser("detect", help="只检查指定模型目录，列出匹配的引擎和文件")
    detect.add_argument("directory", type=Path)
    for action, label in (("setup", "准备模型，试运行成功后启用"), ("verify", "使用已有设置验证真实推理，不改配置")):
        cmd = commands.add_parser(action, help=label)
        cmd.add_argument("target", help="catalog 中的模型短名、引擎组名，或 asr / tts。setup auto --from 可自动匹配")
        if action == "setup":
            src = cmd.add_mutually_exclusive_group()
            src.add_argument("--from", dest="folder", type=Path, help="已解压的模型目录")
            src.add_argument("--download", action="store_true", help="从指定模型的公开地址下载并校验")
            src.add_argument("--archive", type=Path, help="使用本机压缩包，不联网")
            cmd.add_argument("--models-dir", type=Path, help="保存模型的父目录")
            cmd.add_argument("--lexicon", type=Path, help="离线导入 Piper 时的配套词典")
            cmd.add_argument("--dry-run", action="store_true", help="查看操作和缺项，不下载、不推理、不保存")
            cmd.add_argument("--verify-only", action="store_true", help="准备并试运行，保留模型文件，不修改设置")
            cmd.add_argument("--keep-selection", action="store_true", help="配置备用引擎，保留当前选择")
            cmd.add_argument("--if-revision", help="只在指定设置版本上操作")
        cmd.add_argument("--option", action="append", default=[], metavar="KEY=VALUE", help="可多次指定引擎参数")
        cmd.add_argument("--options", help="引擎参数 JSON 文件，- 表示标准输入")
        cmd.add_argument("--language", choices=("zh", "en"), help="合成样例的语言")
        sample = cmd.add_mutually_exclusive_group()
        sample.add_argument("--text", help="指定 TTS 测试句，不外放")
        sample.add_argument("--expression", help="按 TTS 协议解析并试读一个带语气或副语言注释的短句")
        cmd.add_argument("--wav", type=Path, help="指定 ASR 测试 WAV，默认在内存中生成测试语音")
        cmd.add_argument("--expect", help="要求 ASR 结果包含该文字")
        cmd.add_argument("--timeout", type=int, default=300, help="试运行超时秒数")


def catalog(available=None):
    root = library()
    return dict(
        engines={kind + "." + name: plugins.label(kind, name)
                 for kind in ("asr", "tts") for name in (available[kind] if available else plugins.names(kind))},
        library=str(root),
        recipes={name: dict(recipe.describe(), installed=_installed(recipe, root),
                            setup=f"setup {name} --download") for name, recipe in RECIPES.items()},
        help={"plan": "guide --asr Qwen3-ASR --tts MeloTTS",
              "local": "detect <directory> → setup <group> --from <directory>",
              "download": "setup <recipe> --download --dry-run → setup <recipe> --download",
              "advanced": "schema <group> → setup <group> --options <file> --verify-only",
              "validate": "verify asr / verify tts", "rollback": "undo <undo_id>",
              "auto": "setup auto --from <directory> --dry-run",
              "install": "plugins install <wheel> --offline",
              "guide": "docs/settings.md", "plugins": "docs/plugins.md"},
    )


def _installed(recipe, parent):
    root = parent / recipe.bundle.directory
    entries = dict(recipe.bundle.files)
    if recipe.bundle.lexicon:
        entries["lexicon.txt"] = recipe.bundle.lexicon.size
    try:
        return all((root / key).is_file() and (root / key).stat().st_size == size for key, size in entries.items())
    except OSError:
        return False


def _target(settings, args):
    recipe = RECIPES.get(args.target)
    group = recipe.group if recipe else args.target
    if group in ("asr", "tts", "auto"):
        if args.action == "setup" and args.folder:
            matches = [row["group"] for row in discover(args.folder)
                       if group == "auto" or row["group"].startswith(group + ".")]
            if len(matches) != 1:
                raise ValueError("未找到唯一匹配项，请用 detect 查看候选并指定对应的引擎和目录。")
            group = matches[0]
        elif group != "auto":
            name = transact(settings, dict(action="list"))["selected"][group]
            if not name:
                raise ValueError("尚未选择此类引擎，请用 catalog 查看可选项。")
            group += "." + name
    kind, _, name = group.partition(".")
    if kind not in ("asr", "tts") or name not in plugins.names(kind):
        raise ValueError("未找到该语音引擎或安装项，请使用 catalog 查看名称。")
    if (kind == "asr" and (args.text or args.expression is not None)) or (kind == "tts" and (args.wav or args.expect)):
        raise ValueError("ASR 可指定 --wav 和 --expect，TTS 可指定 --text 或 --expression。")
    if args.timeout <= 0:
        raise ValueError("超时秒数应大于零。")
    if args.wav and not args.wav.is_file():
        raise ValueError("未找到测试 WAV。")
    return group, recipe


def _overrides(args, fields, parse, assignment):
    options = {}
    if args.options:
        data = sys.stdin.buffer.read() if args.options == "-" else Path(args.options).read_bytes()
        options = parse(data.decode("utf-8-sig"))
        if not isinstance(options, dict):
            raise ValueError("--options 需要一组引擎选项。")
    for item in args.option:
        k = item.partition("=")[0]
        if k in options:
            raise ValueError(f"重复的配置项 {k}。")
        key, value = assignment(item, fields.get(k, {}).get("type"))
        options[key] = value
    for key, value in options.items():
        if key not in fields:
            raise ValueError(f"未知选项 {key}，请用 schema 查看参数。")
        value = configuration.validate(fields[key], value)
        if fields[key]["type"] in ("file", "directory") and value:
            value = str(Path(value).resolve())
        options[key] = value
    return options


def _folder(args, recipe, report):
    if args.folder:
        if args.models_dir or args.lexicon:
            raise ValueError("已有模型请直接使用 --from 和 --option，不需要安装目录。")
        return args.folder.resolve()
    if not recipe:
        if args.download or args.archive or args.models_dir or args.lexicon:
            raise ValueError("下载或导入压缩包需要指定 catalog 中的模型短名。")
        return None
    if args.lexicon and not (recipe.bundle.lexicon and args.archive):
        raise ValueError("--lexicon 只用于离线导入带配套词典的模型。")
    parent = (args.models_dir or library()).resolve()
    root = parent / recipe.bundle.directory
    report["directory"] = str(root)
    if _installed(recipe, parent):
        report["source"] = "installed"
        return root
    if root.exists():
        raise ValueError("同名模型目录不完整，本次未覆盖。请选择其他 --models-dir 或用 --from 指定目录。")
    if not (args.download or args.archive):
        raise ValueError("未找到已安装的模型。请指定 --from、--archive 或 --download。")
    if args.archive and not args.archive.is_file():
        raise ValueError("未找到模型压缩包。")
    report["source"] = "download" if args.download else "archive"
    report["package"] = recipe.describe()
    if args.dry_run:
        return None
    return model_source.install(parent, archive=args.archive, bundle=recipe.bundle, lexicon=args.lexicon)


def _new_model(group, folder, changes, current, specs):
    """Keep language and tuning preferences but do not carry old files into a different model."""
    if not folder:
        return {}
    return model_options(group, from_folder(group, folder, changes, specs), current, specs)


def _sample_language(args, group, recipe):
    if args.language:
        return args.language
    if recipe:
        return recipe.languages[0]
    return "zh" if group in ("asr.omni_30b", "asr.qwen3_asr", "tts.breeze") else "en"


def run(settings, args, *, describe, schemas, parse, assignment):
    if args.action == "guide":
        from .addons import plugin_status
        from .model_guide import guide
        registry = plugin_status()
        return guide(args, transact(settings, dict(action="list")), registry, catalog(registry["available"]))
    if args.action == "catalog":
        return catalog()
    if args.action == "detect":
        return dict(candidates=discover(args.directory))
    group, recipe = _target(settings, args)
    kind, name = group.split(".", 1)
    fields = configuration.schema(group, describe)
    overrides = _overrides(args, fields, parse, assignment)
    snapshot = transact(settings, dict(action="get", group=group, fields=[], schemas=schemas, stored_only=True))
    revision, current = snapshot["revision"], snapshot["values"]
    planned = dict(group=group, revision=revision, saved=False, source="settings")
    preparing = args.action == "setup"
    if preparing and args.if_revision is not None and args.if_revision != revision:
        raise ValueError("设置已经发生变化，请重新读取当前值。")
    folder = _folder(args, recipe, planned) if preparing else None
    if folder:
        planned["directory"] = str(folder)
        if planned["source"] == "settings":
            planned["source"] = "directory"
    edits = {**_new_model(group, folder, overrides, current, fields), **overrides}
    options = {**current, **edits}
    if group == "tts.breeze":
        from .breeze import missing_reference
        missing = missing_reference(options)
        if missing:
            if preparing and args.dry_run:
                configuration.validate_group(group, {k: v for k, v in options.items() if k != "ref_language"})
                return dict(planned, dry_run=True, selecting=not args.keep_selection, fields=sorted(edits),
                            missing=missing)
            else:
                raise ValueError("Breeze 需要指定参考音频和对应逐字稿，请补齐 " + "、".join(missing))
    configuration.validate_group(group, options)
    patch = {group: edits} if edits else {}
    if preparing and not args.keep_selection:
        patch["engines"] = {kind: name}
    command = dict(action="apply", expected=revision, patch=patch, schemas=schemas)
    if patch:
        transact(settings, dict(command, dry_run=True))
    if preparing and args.dry_run:
        result = dict(planned, dry_run=True, selecting=not args.keep_selection, fields=sorted(edits))
        missing = [key for key, field in fields.items() if field.get("required") is True
                   and field["type"] in ("string", "text", "file", "directory")
                   and not (options.get(key) or "").strip()]
        if (group in ("asr.qwen3_asr", "asr.transducer", "tts.vits") and planned["source"] == "settings"
                and not options.get("model") and "model" not in missing):
            missing.append("model")
        if missing:
            result["missing"] = missing
        return result
    language = _sample_language(args, group, recipe)
    if group == "tts.breeze" and not args.language:
        language = options.get("ref_language", "zh")
    check = dict(kind=kind, spec=dict(name=name, options=options),
                 language=language, text=args.text, expect=args.expect,
                 wav=str(args.wav.resolve()) if args.wav else "")
    if args.expression is not None:
        check["expression"] = args.expression
    report = None
    if name in plugins.BUILTINS[kind]:
        response = transact(settings, dict(action="probe", check=check, expected=revision, timeout=args.timeout))
        report = response["probe"]
    if report is None:
        report = asyncio.run(isolated(check, args.timeout))
    metric = "characters" if kind == "asr" else "samples"
    if (not isinstance(report, dict) or report.get("engine") != group
            or type(report.get(metric)) is not int or report[metric] <= 0):
        raise ValueError("试运行未返回对应引擎的有效结果，设置未修改。")
    planned["verification"] = report
    if preparing and not args.verify_only and patch:
        result = transact(settings, command)
        planned.update(result, saved=bool(result.get("changed")))
    return planned
