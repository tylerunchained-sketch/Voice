"""Read-only, agent-neutral onboarding. Commands are argv arrays, never shell fragments."""
from pathlib import Path
import re
import unicodedata

from . import plugins
from .model_discovery import discover


# An engine can accept more variants than Voice can download. Never choose
# another checkpoint just because its family or version shares a prefix.
_ALIASES = {
    "asr.qwen3_asr": ("Qwen3-ASR 1.7B", "Qwen/Qwen3-ASR-1.7B"),
    "tts.windows": ("系统语音", "Windows SAPI", "SAPI"),
    "tts.ming-tiny": ("Ming-3.0-tts-tiny", "Ming-3.0-tts-tiny-Q8GB"),
}
_ENGINES = {
    "asr.omni_30b": "指定本机服务端口，或提供兼容的 llama-server、模型和音频投影文件。",
    "asr.capswriter": "使用已有的本机 CapsWriter 服务，或指定服务端程序。",
    "tts.breeze": "需要推理程序和模型或已有本机服务，并提供同语言的授权参考声音与逐字稿。",
    "tts.ming-tiny": "插件不含权重。另备模型、上游源码和独立 CUDA Python，或连接可信的本机服务。按模式配置参考声音。",
}


def _key(text):
    return re.sub(r"[\s_·‐‑–-]+", "", unicodedata.normalize("NFKC", text).casefold())


def _targets(kind, name, catalog):
    key = _key(name)
    if not key:
        return []
    choices = {group: label for group, label in catalog["engines"].items() if group.startswith(kind + ".")}
    if kind == "tts":
        choices.setdefault("tts.ming-tiny", "ming-tiny")
    recipes = {slug: recipe["group"] for slug, recipe in catalog["recipes"].items()
               if recipe["group"] in choices and key in map(_key, (
                   slug, recipe["title"], recipe["directory"], *recipe["aliases"]))}
    groups = {group for group, label in choices.items()
              if key in map(_key, (group, group.split(".", 1)[1], label, *_ALIASES.get(group, ())))}
    return sorted(set(recipes) | (groups - set(recipes.values())))


def _commands(plan, target, *arguments):
    command = ["setup", target, *arguments]
    return dict(plan, status="planned", dry_run=[*command, "--dry-run"], setup=command,
                verify=["verify", plan["group"]])


def _directory(kind, folder, group, name, recipe, catalog):
    try:
        rows = [row for row in discover(folder) if row["group"].startswith(kind + ".")]
    except (ValueError, OSError) as error:
        return dict(status="needs_input", missing=["directory"], note=str(error))
    matches = [row for row in rows if not group or row["group"] == group]
    if len(matches) != 1:
        return dict(status="ambiguous" if matches else "needs_input",
                    note="请指定唯一匹配的模型目录，或检查引擎类型和文件布局。",
                    candidates=[dict(group=r["group"], directory=r["directory"]) for r in (matches or rows)])
    row, = matches
    group = row["group"]
    plan = dict(group=group, source="directory", directory=row["directory"], schema=["schema", group],
                missing=row["missing"], choices=row["choices"], note="目录检查只识别文件结构，请核对具体型号。")
    if row["missing"] or row["choices"]:
        return dict(plan, status="needs_input", detect=["detect", str(folder)])
    # A layout identifies the adapter, not the checkpoint. In particular
    # Melo and Piper share tts.vits. Do not silently swap a named model.
    root = Path(row["directory"])
    if recipe or name:
        known = {slug for slug, data in catalog["recipes"].items()
                 if data["directory"].casefold() == root.name.casefold()}
        if group == "tts.vits":
            if (root / "new_heteronym.fst").is_file():
                known.add("melo-zh-en")
            if (root / "en_US-lessac-medium.onnx.json").is_file():
                known.add("piper-en")
        wrong_size = (group == "asr.qwen3_asr" and "qwen3-asr" in known
                      and _key(name) in map(_key, _ALIASES[group]))
        if wrong_size or (recipe and known - {recipe}):
            return dict(plan, status="needs_input", note="目录与指定模型不符，请重新核对。", detected=sorted(known))
    if group in _ENGINES:
        plan["note"] = _ENGINES[group]
    if row["options"].get("backend") == "gguf":
        plan["note"] = "GGUF 还需装有 qwen_asr_gguf 的推理环境。请核对 gguf_python 和设备。"
    return _commands(plan, group, "--from", row["directory"])


def _plan(kind, name, folder, catalog, registry, listed):
    targets = _targets(kind, name, catalog) if name is not None else []
    if name is not None and not targets:
        return dict(status="unknown", entry_point="voice.v1." + kind, docs="docs/plugins.md",
                    note="未找到匹配项。请核对型号、兼容格式或可信适配插件，勿把模型名当作软件包名安装。")
    if len(targets) > 1:
        return dict(status="ambiguous", candidates=targets, note="请用完整的引擎组名或模型短名重试。")
    target = targets[0] if targets else None
    recipe = catalog["recipes"].get(target)
    group = recipe["group"] if recipe else target
    plan = dict(group=group, schema=["schema", group])
    if group == "tts.ming-tiny" and group not in catalog["engines"]:
        plan.update(status="install_plugin", note=_ENGINES[group], docs="docs/engines.md")
        if "ming-tiny" in registry["bundled"]:
            plan.update(install=["plugins", "install", "ming-tiny"], restart_required=True)
        return plan
    if group and group not in listed["groups"]:
        return dict(plan, status="restart_required", note="当前面板尚未发现此插件，请完全退出 Voice 后再打开。")
    if group and group.split(".", 1)[1] not in plugins.BUILTINS[kind]:
        # A third-party schema is executable code. Only load it on explicit
        # request, even when the plugin has already been installed.
        note = _ENGINES.get(group, "请先查 schema，按插件定义提供参数。model 为目录类型时可用 --from。")
        command = ["setup", group]
        if folder is not None:
            command += ["--from", str(folder)]
        return dict(plan, status="needs_input", note=note, dry_run=[*command, "--dry-run"])
    if folder is not None:
        return _directory(kind, folder, group, name, target if recipe else None, catalog)
    if recipe:
        plan.update(recipe=target, title=recipe["title"], languages=recipe["languages"], details=recipe["details"],
                    download_bytes=0 if recipe["installed"] else recipe["download_bytes"])
        if recipe["installed"]:
            return _commands(dict(plan, source="installed"), target)
        if (Path(catalog["library"]) / recipe["directory"]).exists():
            return dict(plan, status="needs_input", note="同名目录不完整。请用 --models-dir 指定新位置，或检查已有目录。")
        return _commands(dict(plan, source="download"), target, "--download")
    if group == "tts.windows":
        return _commands(dict(plan, source="system"), group)
    note = _ENGINES.get(group, f"请用 --{kind}-dir 传入已有模型目录，或查询 schema 后指定参数。")
    return dict(plan, status="needs_input", note=note, dry_run=["setup", group, "--dry-run"])


def guide(args, listed, registry, catalog):
    plans = {}
    for kind in ("asr", "tts"):
        name, folder = getattr(args, kind), getattr(args, kind + "_dir")
        if name is not None or folder is not None:
            plan = _plan(kind, name, folder, catalog, registry, listed)
            if (plan.get("group") == kind + "." + listed["selected"][kind]
                    and plan["group"] in catalog["engines"] and plan["group"] in listed["groups"]):
                plan["verify_current"] = ["verify", kind]
            plans[kind] = plan
    companion = dict(registry.get("standalone", {}).get("companion", {}))
    installed = "companion" in registry["available"]["extension"]
    registered = "extension.companion" in listed["groups"]
    companion.update(installed=installed, registration_pending=installed != registered, docs="docs/companion.md")
    if companion.get("filename"):
        companion.update(install=["plugins", "install", companion["filename"], "--offline"],
                         restart_after_install=True)
    result = dict(
        guide_version=1, saved=False, portable=registry["portable"], profile=listed["profile"],
        selected=listed["selected"], revision=listed["revision"], plans=plans,
        engines=catalog["engines"], recipes={slug: data["title"] for slug, data in catalog["recipes"].items()},
        bundled=registry["bundled"], companion=companion,
        help=dict(example=["guide", "--asr", "Qwen3-ASR", "--tts", "MeloTTS"], catalog=["catalog"],
                  local=["guide", "--asr-dir", "<asr-directory>", "--tts-dir", "<tts-directory>"],
                  plugins=["plugins", "list"],
                  undo=["undo", "<undo_id>"], docs="docs/agent-quickstart.md",
                  steps="命令数组为 VoiceCtl 的参数。按需只选 --asr 或 --tts。先检查现有模型与具体版本。"
                        "对 planned 逐项运行 dry_run，核对缺项、来源和下载量，再执行 setup 并检查 verification。"
                        "每步保留 undo_id。新装插件后请重开面板。",
                  asr="无需启用 TTS。无可用系统音色时，给 setup 或 verify 加 --wav 指定同语言的测试 WAV。"),
    )
    if not plans or "tts" in plans:
        from .tts_plugin import guidance
        plan = plans.get("tts")
        if not plan or plan["status"] == "unknown" or (not plan.get("group") and plan["status"] == "needs_input"):
            result["tts_plugin"] = guidance()
            if plan:
                plan.setdefault("missing", result["tts_plugin"]["missing"])
                plan.update(plugin=result["tts_plugin"]["init"],
                            note=plan["note"] + " 如需新增适配器，请查看 tts_plugin 和 docs/tts-plugin.md。")
        else:
            result["help"]["tts_plugin"] = "已装插件缺少原生能力时，先查 tts-skill，再按 docs/tts-plugin.md 补适配。"
        current = listed["selected"]["tts"]
        target = plans.get("tts", {}).get("group")
        after_setup = ["tts-skill"] if not plans else None
        if target:
            after_setup = ["tts-skill", target.split(".", 1)[1]]
        result["tts_skill"] = dict(
            current=["tts-skill"] if current else None,
            after_setup=after_setup,
            note="只听写时跳过。需要语气或声音标签时，让生成回复的外部 Agent 查询当前引擎。"
                 "目标引擎安装配置后用 after_setup 查询，换引擎时重查。以 protocol 为准，"
                 "读取 skill 或 fallback。普通朗读无需安装 Skill，Voice 内部可播报对话会自动提供指引。",
        )
    return result
