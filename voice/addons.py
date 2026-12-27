"""Optional desktop extensions and the portable package manager used by VoiceCtl."""
from contextlib import redirect_stdout
import json
from pathlib import Path
import sys

from . import plugins
from .configuration import profile_name, values


_BUNDLES = ("companion", "ming-tiny")


def bundle(root=None, name="companion"):
    if name not in _BUNDLES:
        return None
    root = root or Path(sys.executable).resolve().parent.parent
    package = "voice_" + name.replace("-", "_")
    wheels = list((root / "addons" / name).glob(f"{package}-*-py3-none-any.whl"))
    return wheels[0] if len(wheels) == 1 else None


def installed(settings):
    """Only enabled extensions travel to the channel worker, never to a speech plugin."""
    return {name: options for name in plugins.names("extension")
            if (options := values(settings, "extension." + name)).get("enabled") is True}


def identity(settings):
    options = values(settings, "channel.discord")
    return dict(profile=profile_name(), discord={k: options.get(k, "") for k in
                ("guild", "user", "channel", "profiles", "default_profile", "mode", "voice")})


def commands_for_addons(commands):
    registry = commands.add_parser("plugins", help="列出组件，或在便携版中安装、更新和回退插件")
    sub = registry.add_subparsers(dest="operation", required=True)
    sub.add_parser("list")
    install = sub.add_parser("install", help="独立 .voiceaddon、插件 wheel、可信 PyPI 项目或随包的 ming-tiny")
    install.add_argument("source", help="陪伴扩展请提供下载的 .voiceaddon 文件路径，自动离线安装")
    install.add_argument("--offline", action="store_true")
    install.add_argument("--index", action="store_true")
    sub.add_parser("remove").add_argument("source")
    sub.add_parser("rollback")
    addon = commands.add_parser("extension", help="调用扩展的本地管理命令，用 help 查询可用操作")
    addon.add_argument("name")
    addon.add_argument("operation", nargs="?", default="help")
    addon.add_argument("--data", help="JSON 参数文件，或用 - 从标准输入读取")


def change_registry(registry, args, bundles):
    if args.operation == "install" and args.source.casefold() in _BUNDLES and not args.index:
        name = args.source.casefold()
        wheel = bundles.get(name)
        if not wheel:
            if name == "companion":
                raise ValueError('请用 plugins list 查询配套的独立文件，再运行 plugins install "文件路径.voiceaddon" --offline。')
            raise ValueError(f"无法确定随包的 {args.source} 安装文件，请检查解压目录。")
        registry.change("install", str(wheel), offline=True)
    elif args.operation != "list":
        registry.change(args.operation, getattr(args, "source", None),
                        offline=getattr(args, "offline", False), index=getattr(args, "index", False))
    return _registered(registry)


def _registered(registry):
    return [dict(package=n, version=v, entries=e) for n, v, e in registry.show()]


def _portable():
    root = Path(sys.executable).resolve().parent.parent
    bundles = {name: wheel for name in _BUNDLES if (wheel := bundle(root, name))}
    if (root / "runtime/python315._pth").is_file() and (root / "app/package_plugins.py").is_file():
        from package_plugins import Registry
        return Registry(root), bundles
    return None, bundles


def plugin_status():
    registry, bundles = _portable()
    info = dict(portable=registry is not None, bundled=list(bundles), standalone={},
                available={kind: plugins.names(kind) for kind in plugins.KINDS})
    if registry is not None:
        info.update(installed=_registered(registry), standalone=registry.standalone())
    return info


def execute_addon(settings, args, parse):
    if args.action == "extension":
        data = {} if not args.data else parse(sys.stdin.buffer.read() if args.data == "-" else Path(args.data).read_bytes())
        if not isinstance(data, dict):
            raise ValueError("扩展管理参数需要 JSON 对象。")
        with redirect_stdout(sys.stderr):
            extension = plugins.load("extension", args.name)
            result = extension.manage(args.operation, data, options=values(settings, "extension." + args.name),
                                      identity=identity(settings))
        return dict(extension=args.name, operation=args.operation, result=result)

    if args.operation == "list":
        return plugin_status()
    registry, bundles = _portable()
    if registry is None:
        raise ValueError("开发环境请使用运行 Voice 的 Python 环境安装或移除插件。")
    return dict(portable=True, bundled=list(bundles), installed=change_registry(registry, args, bundles),
                restart_required=True, note="新命令可立即使用。已打开的 Voice 完全退出后再启动即可生效。")


def open_panel():
    from PySide6.QtWidgets import QApplication
    from .widgets import apply_app_theme, make_icon

    app = QApplication(sys.argv)
    apply_app_theme(app)
    app.setWindowIcon(make_icon())
    name = sys.argv[1]
    try:
        args = json.loads(sys.stdin.buffer.readline())
        panel = plugins.load("extension", name).panel(**args)
        panel.show()
        return app.exec()
    except Exception as error:
        sys.stdout.buffer.write(json.dumps({"error": str(error)}, ensure_ascii=False).encode("utf-8"))
        return 1


if __name__ == "__main__":
    raise SystemExit(open_panel())
