"""Apply an extracted Windows release from a separate, clean copy of Voice.

Programs are swapped as directories. Profiles and mutable data stay in place.
Nothing here downloads, launches a desktop session or requests elevation.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import hashlib
from importlib.metadata import distributions
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

from PySide6.QtCore import QSettings

from . import configuration, environment
from .addons import bundle
from .config_store import lock_for

if (Path(__file__).resolve().parents[1] / "package_plugins.py").is_file():
    import package_plugins as plugins
else:
    from tools import package_plugins as plugins


_REQUIRED = {"Voice.exe", "VoiceCtl.exe", "runtime/python.exe", "runtime/python315._pth",
             "app/voice/__init__.py", "THIRD_PARTY.json"}
_MARKERS = ("Voice.profile", "Voice.home")


def _sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _local(path):
    path = Path(os.path.abspath(path))
    if path.drive.startswith("\\") or path == path.parent:
        raise ValueError("请使用本机的实际 Voice 目录，不能选择磁盘根目录或链接。")
    resolved = path.resolve()
    if resolved != path:
        raise ValueError("请使用本机的实际 Voice 目录，不能选择磁盘根目录或链接。")
    return resolved


def _files(folder):
    """Never follow junctions, even when copying a previously installed plugin."""
    for file in folder.iterdir():
        if file.is_symlink() or file.is_junction():
            raise ValueError(f"发现链接，未执行升级。请先检查 {file.name}。")
        if file.is_dir():
            yield from _files(file)
        else:
            yield file


def _version(folder):
    if not all((folder / name).is_file() for name in _REQUIRED | {"SHA256SUMS"}):
        raise ValueError("请选择包含 Voice.exe 的完整安装目录。")
    meta = json.loads((folder / "THIRD_PARTY.json").read_text(encoding="utf-8"))
    version = meta["Voice"]["version"]
    if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][a-zA-Z0-9.-]+)?", version):
        raise ValueError("Voice 版本清单无效。")
    return version


def _number(version):
    return tuple(map(int, re.split("[-+]", version)[0].split(".")))


def _inventory(folder):
    report = {}
    for line in (folder / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        digest, _, name = line.partition("  ")
        if (not re.fullmatch("[a-f0-9]{64}", digest) or not name or name in report
                or any(not x or x.endswith((".", " ")) for x in name.split("/")) or "\\" in name or ":" in name):
            raise ValueError("便携包文件清单无效。")
        report[name] = digest
    if not _REQUIRED <= report.keys():
        raise ValueError("便携包文件清单不完整。")
    return report


def _package(folder, stage=None):
    """Copy only inventory entries. Verify the bytes actually staged."""
    report = _inventory(folder)
    if any(x in report for x in _MARKERS) or any(x.startswith("extensions/") for x in report):
        raise ValueError("请单独解压全新安装包，不要从已配置的版本运行升级。")
    if (environment.managed_root(folder) or environment.profile_name(folder)
            or plugins.Registry(folder).read() != ([], None)):
        raise ValueError("请从单独解压、尚未安装插件和配置的新版目录运行升级。")
    for name, digest in report.items():
        file = folder / name
        if file.resolve() != file or not file.is_file():
            raise ValueError(f"新版文件缺失或指向其他位置，请重新解压。{name}")
        if stage is not None:
            target = stage / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(file, target)
            file = target
        if _sha(file) != digest:
            raise ValueError(f"新版文件校验失败，请重新解压。{name}")
    if stage is not None:
        shutil.copyfile(folder / "SHA256SUMS", stage / "SHA256SUMS")
        if _inventory(stage) != report:
            raise ValueError("升级期间文件清单发生变化，请重试。")


def _check_old(folder):
    # Files placed under the old executable by the user might be data or custom
    # libraries. Never silently relocate them into a backup and break their paths.
    inventory = _inventory(folder)
    for file in _files(folder):
        name = file.relative_to(folder).as_posix()
        if (name in inventory or name == "SHA256SUMS" or name in _MARKERS
                or name.startswith("runtime/Lib/site-packages/comtypes/gen/")
                or name.startswith("extensions/") or "__pycache__" in file.relative_to(folder).parts):
            continue
        raise ValueError(f"旧程序目录含有额外文件 {name}。请先备份并移到程序目录之外，确认设置仍可用。")


@dataclass(frozen=True)
class _Profile:
    name: str
    managed: bool
    settings: Path


def _profile(folder):
    name = environment.profile_name(folder)
    root = environment.managed_root(folder)
    base = root or (Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "VoiceFramework" if name else None)
    path = Path(configuration.settings_for(name, base).fileName())
    if path.resolve().is_relative_to(folder) or path.resolve() != path:
        raise ValueError("配置在待替换的程序目录内，请先移出并验证。")
    return _Profile(name, root is not None, path)


def _backup_settings(path, suffix):
    if not path.exists():
        return ""
    folder = Path(str(path) + ".backups")
    if folder.resolve() != folder or path.resolve() != path:
        raise ValueError("设置或备份目录指向其他位置，请先核对。")
    folder.mkdir(exist_ok=True)
    copy = folder / f"before-upgrade-{suffix}.ini"
    with path.open("rb") as src, copy.open("xb") as out:
        shutil.copyfileobj(src, out)
    if _sha(copy) != _sha(path):
        raise ValueError("个人设置备份校验失败，未更换程序。")
    return str(copy)


@contextmanager
def _exclusive(profile):
    # The same mutex used by the real desktop. Never signal or terminate an owner.
    from .win_process import SingleInstance
    with SingleInstance.for_profile(profile.name) as instance:
        if not instance.primary:
            raise RuntimeError("请先保存录音和草稿，并从托盘完全退出 Voice。")
        lock = lock_for(QSettings(str(profile.settings), QSettings.Format.IniFormat))
        if not lock.tryLock(0):
            raise RuntimeError("配置正在使用，请稍后重试。")
        try:
            yield
        finally:
            lock.unlock()


def _active(folder):
    registry = plugins.Registry(folder)
    info = []
    for key in registry.read()[0]:
        name, version, entries = plugins.describe(registry.directory / key)
        info.append((key, plugins.canonical(name), version, sorted(entries)))
    if len({item[1] for item in info}) != len(info):
        raise ValueError("已安装插件有重复的发行包名，请先在旧版核对。")
    return info


def _companion(source, active, selected):
    if not any(name == "voice-companion" for _, name, _, _ in active):
        return None, []
    expected = plugins.Registry(source).standalone().get("companion")
    if not expected:
        raise ValueError("缺少新版配套的陪伴扩展清单。")
    if selected is None:
        for folder in (source, source.parent):
            file = folder / expected["filename"]
            try:
                if file.is_file() and _sha(file) == expected["sha256"]:
                    return file, []
            except OSError:
                continue
        # A partial automatic download must still let the user pick another file.
        return None, [expected["filename"]]
    file = Path(selected).resolve()
    if file.suffix.lower() != ".voiceaddon" or not file.is_file() or _sha(file) != expected["sha256"]:
        raise ValueError(f"陪伴扩展不匹配，请选择 {expected['filename']}。")
    return file, []


def _install_plugins(target, stage, active, companion):
    registry = plugins.Registry(stage)
    copied = []
    for key, name, _, _ in active:
        if name == "voice-companion":
            registry.change("install", str(companion), offline=True)
        elif name == "voice-ming-tiny":
            wheel = bundle(stage, "ming-tiny")
            if not wheel:
                raise ValueError("找不到新版 Ming 插件。")
            registry.change("install", str(wheel), offline=True)
        else:
            # Never import third-party code from the old app during an upgrade.
            src = target / "extensions" / key
            dest = registry.directory / key
            for file in _files(src):
                new = dest / file.relative_to(src)
                new.parent.mkdir(exist_ok=True, parents=True)
                shutil.copyfile(file, new)
                if _sha(file) != _sha(new):
                    raise ValueError(f"插件 {name} 复制校验失败。")
            copied.append(key)
    current = registry.read()[0] + copied
    sites = [registry.directory / key for key in current]
    plugins.validate(sites)
    if copied:
        runtime = registry.runtime / "Lib/site-packages"
        versions = {plugins.canonical(d.name): d.version for d in distributions(path=[str(runtime)])}
        for key in copied:
            for dist in distributions(path=[str(registry.directory / key)]):
                if versions.get(plugins.canonical(dist.name), dist.version) != dist.version:
                    raise ValueError(f"插件依赖 {dist.name} 与新版运行环境不兼容，请先更新插件。")
    # Match the old order, but only activate newly installed official versions.
    by_name = {plugins.canonical(plugins.describe(registry.directory / key)[0]): key for key in current}
    registry.path.write_text(plugins.manifest([by_name[item[1]] for item in active]),
                             encoding="utf-8", newline="\n")
    if [(n, e) for _, n, _, e in _active(stage)] != [(n, e) for _, n, _, e in active]:
        raise ValueError("升级后插件入口发生变化，请先核对插件兼容性。")


def _smoke(stage, work):
    env = plugins.build_env(work, stage / "runtime")
    env["QT_QPA_PLATFORM"] = "offscreen"
    result = subprocess.run([stage / "runtime/python.exe", "-B", "-I", "-X", "utf8",
                             "-m", "package_check", "voice"], cwd=work, env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=100, creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode:
        raise RuntimeError("新版自检失败，已保留当前安装。")


def _rename(source, destination):
    # A recently closed process or Windows scanner can briefly retain a handle.
    for attempt in range(6):
        try:
            source.rename(destination)
            return
        except PermissionError:
            if attempt == 5 or destination.exists():
                raise
            time.sleep(0.05 * (attempt + 1))


def _swap(target, candidate, backup):
    """Each rename is on one volume. On a failed second step restore the old name."""
    _rename(target, backup)
    try:
        _rename(candidate, target)
    except BaseException:
        try:
            _rename(backup, target)
        except OSError as problem:
            raise RuntimeError(f"未能自动恢复，原程序保存在 {backup}。请勿覆盖新出现的目录。") from problem
        raise


def _backup_path(target, suffix):
    return target.with_name(f"{target.name}.previous-{suffix}")


def _run(source, target, *, companion, rollback, dry_run):
    source, target = _local(source), _local(target)
    if rollback is not None and companion is not None:
        raise ValueError("回退程序时不能另选陪伴扩展。")
    if source.is_relative_to(target) or target.is_relative_to(source):
        raise ValueError("请从另行解压的新版运行升级，安装目录不能重叠。")
    original = _version(target)
    _check_old(target)
    profile = _profile(target)
    active = _active(target)
    missing = []
    if rollback is not None:
        candidate = _local(rollback)
        if (candidate.parent != target.parent or not re.fullmatch(
                re.escape(target.name) + r"\.previous-\d{8}-\d{6}-[a-f0-9]{12}", candidate.name, re.IGNORECASE)
                or source.is_relative_to(candidate) or candidate.is_relative_to(source)):
            raise ValueError("请选择这份安装生成的同级程序备份目录。")
        incoming = _version(candidate)
        _check_old(candidate)
        if _profile(candidate) != profile:
            raise ValueError("备份与当前配置不一致，请核对要回退的版本。")
        restored = _active(candidate)
    else:
        incoming = _version(source)
        if _number(incoming) < _number(original):
            raise ValueError("新版版本号更低，请使用回退功能。")
        companion, missing = _companion(source, active, companion)
        if dry_run:
            _package(source)
    result = dict(target=str(target), from_version=original, to_version=incoming,
                  profile=profile.name or "default", managed=profile.managed, dry_run=dry_run,
                  plugins=[p[1] for p in (restored if rollback is not None else active)],
                  missing=missing, backup="", settings_backup="")
    if dry_run:
        return result
    if missing:
        raise ValueError(f"请先下载配套的 {missing[0]}。")
    suffix = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid4().hex[:12]
    backup = _backup_path(target, suffix)
    with _exclusive(profile), tempfile.TemporaryDirectory(prefix=".voice-upgrade-", dir=target.parent,
                                                        ignore_cleanup_errors=True) as work:
        work = Path(work)
        if rollback is None:
            candidate = work / "Voice"
            _package(source, candidate)
            _smoke(candidate, work)
            for name in _MARKERS:
                if (target / name).is_file():
                    shutil.copyfile(target / name, candidate / name)
            _install_plugins(target, candidate, active, companion)
        _check_old(target)
        if (_active(target) != active or _profile(target) != profile or _version(target) != original
                or _version(candidate) != incoming or environment.profile_name(candidate) != profile.name
                or bool(environment.managed_root(candidate)) != profile.managed
                or (rollback is not None and _active(candidate) != restored)):
            raise ValueError("升级期间安装发生变化，请关闭其他管理窗口后重试。")
        result["settings_backup"] = _backup_settings(profile.settings, suffix)
        _swap(target, candidate, backup)
        result["backup"] = str(backup)
    return result


def run(target, *, companion=None, rollback=None, dry_run=False):
    """Upgrade a second installation using this copy's verified package files."""
    source = Path(sys.executable).resolve().parent.parent
    try:
        return _run(source, target, companion=companion, rollback=rollback, dry_run=dry_run)
    except (KeyError, TypeError, AttributeError, IndexError) as error:
        raise ValueError("安装清单无效，请核对完整的 Voice 程序包。") from error
