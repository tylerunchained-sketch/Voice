"""Inspect and edit the exact local settings used by the Voice desktop application."""
import argparse
import json
import os
import sqlite3
from pathlib import Path
import subprocess
import sys

from PySide6.QtCore import QCoreApplication

from . import configuration as config
from . import plugins
from .control import transact
from .environment import KEYS, plain_environment
from .service import interpreter


def _parse(text):
    def pairs(items):
        obj = {}
        for key, value in items:
            if key in obj:
                raise ValueError(f"重复的配置项 {key}。")
            obj[key] = value
        return obj

    def invalid(value):
        raise ValueError(f"无效的 JSON 数值 {value}。")

    return json.loads(text, object_pairs_hook=pairs, parse_constant=invalid)


def _inspect(kind, name):
    result = subprocess.run(
        [interpreter(), "-B", "-m", "voice.runtime", "--describe", kind, name],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=plain_environment(),
        creationflags=subprocess.CREATE_NO_WINDOW, timeout=45,
    )
    if result.returncode:
        raise ValueError("读取引擎定义失败，请检查相应插件。")
    info = _parse(result.stdout)
    if "error" in info:
        raise ValueError(info["error"])
    return info


class _VoiceParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(f"{self.prog} {message}。请用 {self.prog} --help 查看示例。")


def _upgrade_path(value):
    if not value.strip():
        raise argparse.ArgumentTypeError("请提供非空路径。")
    return Path(value)


def _parser():
    parser = _VoiceParser(prog="VoiceCtl", description="读取和管理本机 Voice 设置，输出 UTF-8 JSON。")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("list", help="列出全部设置组和已选引擎")
    commands.add_parser("devices", help="枚举本机音频设备，不开麦或播放")
    commands.add_parser("status", help="查看面板和会话，返回当前设置版本")
    app = commands.add_parser("app", help="本机后台状态与安全启停，不打开面板", allow_abbrev=False)
    operations = app.add_subparsers(dest="operation", required=True)
    for name, help_text in (("status", "查看状态和阻塞原因"), ("start", "后台启动"),
                            ("stop", "空闲时正常退出"), ("restart", "安全退出后后台启动")):
        cmd = operations.add_parser(name, help=help_text, allow_abbrev=False,
                                    description="单次本机核验最多 4 秒，启动和退出各最多等 15 秒。忙时默认立即拒绝。")
        if name in ("stop", "restart"):
            cmd.add_argument("--dry-run", action="store_true", help="仅检查，保留原实例")
            cmd.add_argument("--wait-idle", type=int, default=0, metavar="SECONDS", help="等待空闲 0 到 300 秒")
            cmd.add_argument("--instance", help="仅操作 app status 返回的此实例")
        if name in ("start", "restart"):
            cmd.add_argument("--without-tts", action="store_true", help="仅本次新进程保持 TTS 卸载")
    commands.add_parser("schema", help="查询可用参数、类型、默认值和范围").add_argument("group")
    tts_skill = commands.add_parser("tts-skill", help="读取指定或当前启用 TTS 引擎的协议与生效中的表达规则")
    tts_skill.add_argument("engine", nargs="?", help="TTS 入口点名称（留空则读取当前选中的 TTS）")
    tts_skill.add_argument("--known", default="", help="已读 Skill 版本号，同版仅返回协议与版本状态")
    asr_skill = commands.add_parser("asr-skill", help="读取指定或当前启用 ASR 引擎的能力协议与说明")
    asr_skill.add_argument("engine", nargs="?", help="ASR 入口点名称（留空则读取当前选中的 ASR）")
    asr_skill.add_argument("--known", default="", help="已读 Skill 版本号，同版仅返回协议与版本状态")
    get = commands.add_parser("get", help="读取指定设置组或选中的字段")
    get.add_argument("group")
    get.add_argument("fields", nargs="*")
    edit = commands.add_parser("set", help="修改一组，例如 set tts.breeze temperature=0.8 top_k=48")
    edit.add_argument("group")
    edit.add_argument("assignments", nargs="+", metavar="KEY=VALUE")
    patch = commands.add_parser("apply", help="从 UTF-8 JSON 文件或标准输入 - 批量修改")
    patch.add_argument("file", nargs="?", default="-")
    undo = commands.add_parser("undo", help="恢复一次更改，保留无关设置")
    undo.add_argument("undo_id")
    for cmd in (edit, patch, undo):
        cmd.add_argument("--dry-run", action="store_true", help="只检查，不写入")
        cmd.add_argument("--if-revision", help="仅当上次读取的版本仍是当前版本时写入")
    live = commands.add_parser("session", help="调整正在运行的桌面或频道会话")
    live.add_argument("session", choices=["desktop", "channel"])
    live.add_argument("assignment", metavar="KEY=VALUE")
    live.add_argument("--scope", help="status 返回的会话版本标识")
    upgrade = commands.add_parser(
        "upgrade", help="从单独解压的新版升级或回退已有安装", allow_abbrev=False,
        description="从单独解压的新版运行。先用 --dry-run 预检，实际操作前请从托盘退出 Voice。")
    upgrade.add_argument("target", type=_upgrade_path, help="原安装目录（含 Voice.exe）")
    upgrade.add_argument("--companion", type=_upgrade_path, metavar="PATH", help="与新版配套的 .voiceaddon 文件")
    upgrade.add_argument("--rollback", type=_upgrade_path, metavar="PATH", help="回退到指定程序备份，保留当前用户数据")
    upgrade.add_argument("--dry-run", action="store_true", help="仅预检，无需退出 Voice")
    from .addons import commands_for_addons
    commands_for_addons(commands)
    from .onboarding import add_commands
    add_commands(commands)
    from .tts_plugin import add_commands as add_tts_plugin_commands
    add_tts_plugin_commands(commands)
    return parser


def _assignment(pair, kind):
    key, sep, value = pair.partition("=")
    if not sep or not key:
        raise ValueError("请使用 key=value 格式。")
    if kind in ("int", "float", "bool", "projects", "snippets") or kind == "device" and value.startswith("{"):
        value = _parse(value)
    return key, value


def _token(status, state):
    return f"{status['instance']}.{state['id']}.{state['scope']['revision']}"


def execute(settings, args):
    schemas = {}

    def describe(kind, name):
        key = f"{kind}.{name}"
        if name in plugins.BUILTINS.get(kind, {}) and key != "tts.windows":
            return plugins.describe(kind, name)
        if key not in schemas:
            schemas[key] = _inspect(kind, name)["fields"]
        return schemas[key]

    action = args.action
    if action == "app":
        from .lifecycle import run
        return run(settings, args)
    if action == "upgrade":
        from .upgrade import run
        return run(args.target, companion=args.companion, rollback=args.rollback, dry_run=args.dry_run)
    if action == "tts-plugin":
        from .tts_plugin import run
        return run(args, _parse)
    if action in ("plugins", "extension"):
        from .addons import execute_addon
        return execute_addon(settings, args, _parse)
    if action in ("guide", "setup", "verify", "catalog", "detect"):
        from .onboarding import run
        return run(settings, args, describe=describe, schemas=schemas, parse=_parse, assignment=_assignment)
    if action == "devices":
        return _inspect("devices", "audio")
    if action == "tts-skill":
        engine = args.engine
        if not engine:
            listed = transact(settings, dict(action="list"))
            engine = (listed.get("selected") or {}).get("tts") or ""
        if not engine:
            raise ValueError("当前未启用 TTS 引擎，请指定引擎名称或先选择 TTS。")
        from .tts_skill import saved_skill, skill_response
        info = (plugins.describe_tts_skill(engine) if engine in plugins.BUILTINS["tts"]
                else _inspect("tts_skill", engine))
        settings.sync()
        try:
            custom = saved_skill(settings, engine)
        except ValueError as error:
            custom = None
            info["warning"] = str(error)
        result = skill_response(info, custom, known=args.known)
        result["entry_point"] = engine
        return {k: v for k, v in result.items() if k != "ok"}
    if action == "asr-skill":
        engine = args.engine
        if not engine:
            listed = transact(settings, dict(action="list"))
            engine = (listed.get("selected") or {}).get("asr") or ""
        if not engine:
            raise ValueError("当前未启用 ASR 引擎，请指定引擎名称或先选择 ASR。")
        if engine in plugins.BUILTINS["asr"]:
            result = plugins.describe_asr_skill(engine, known=args.known)
        else:
            info = _inspect("asr_skill", engine)
            if args.known and info.get("revision") == args.known:
                info = {k: v for k, v in info.items() if k != "skill"}
                info["unchanged"] = True
            result = info
        return {k: v for k, v in result.items() if k != "ok"}
    if action == "schema":
        return dict(group=args.group, fields=config.schema(args.group, describe))
    if action == "list":
        return transact(settings, dict(action="list"))
    if action == "get":
        config.schema(args.group, describe)
        return transact(settings, dict(action="get", group=args.group, fields=args.fields, schemas=schemas))
    if action in ("status", "session"):
        status = transact(settings, dict(action="status"))
        for state in status["sessions"].values():
            state["token"] = _token(status, state)
        if action == "status":
            status["app_status"] = "VoiceCtl app status"
            return status
        state = status["sessions"].get(args.session)
        if not state:
            raise ValueError("当前没有这个会话，请用 status 核对。")
        if args.scope and args.scope != _token(status, state):
            raise ValueError("会话已更换，请再次查询状态。")
        field = args.assignment.partition("=")[0]
        key, value = _assignment(args.assignment, "bool" if field in ("barge", "outdoor_enabled") else "string")
        return transact(settings, dict(action="session", session=args.session, field=key,
                                       value=value, scope=state["scope"], id=state["id"], instance=status["instance"]))
    request = dict(action="apply", expected=args.if_revision, dry_run=args.dry_run)
    if action == "undo":
        request.update(action="undo", undo_id=args.undo_id)
    else:
        if action == "apply":
            data = sys.stdin.buffer.read() if args.file == "-" else Path(args.file).read_bytes()
            patch = _parse(data.decode("utf-8-sig"))
        else:
            specs = config.schema(args.group, describe)
            changes = {}
            for item in args.assignments:
                name = item.partition("=")[0]
                spec = specs.get(name, {})
                key, value = _assignment(item, spec.get("type"))
                if key in changes:
                    raise ValueError(f"重复的配置项 {key}。")
                if spec.get("type") == "choice" and all(v != value for _, v in spec["choices"]):
                    try:
                        value = _parse(value)
                    except ValueError:
                        pass
                changes[key] = value
            patch = {args.group: changes}
        if not isinstance(patch, dict):
            raise ValueError("请提供按设置组组织的 JSON 对象。")
        for group in patch:
            config.schema(group, describe)
        request.update(patch=patch, schemas=schemas)
    return transact(settings, request)


def main(argv=None, *, settings=None):
    for key in KEYS:
        os.environ.pop(key, None)
    app = QCoreApplication.instance() or QCoreApplication(["VoiceCtl"])
    argv = sys.argv[1:] if argv is None else argv
    lifecycle = bool(argv and argv[0] == "app")
    args = None
    try:
        args = _parser().parse_args(argv)
        # Upgrade reads the target's configuration, never the fresh package's profile.
        if settings is None and args.action != "upgrade":
            settings = config.user_settings()
        result = execute(settings, args)
        response = dict(ok=not (lifecycle and "error" in result), **result)
        output = json.dumps(response, ensure_ascii=False, allow_nan=False).encode("utf8")
    except (ValueError, OSError, TypeError, KeyError, RuntimeError, OverflowError, sqlite3.Error,
            ImportError, subprocess.SubprocessError) as error:
        if lifecycle:
            response = dict(ok=False, error="invalid_arguments" if args is None else "control_unavailable")
        else:
            response = dict(ok=False, error=str(error) or type(error).__name__)
        if not lifecycle and isinstance(error, ValueError) and hasattr(error, "missing"):
            response["missing"] = error.missing
        output = json.dumps(response, ensure_ascii=False).encode("utf8", "replace")
    sys.stdout.buffer.write(output + b"\n")
    sys.stdout.buffer.flush()
    del app
    return 0 if response["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
