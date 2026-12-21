"""Portable plugin manager. Each install starts in a new folder and switches atomically."""
import argparse
from contextlib import ExitStack, contextmanager, suppress
from importlib.metadata import distributions
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from uuid import uuid4


BASE_PATHS = (
    "python315.zip", ".", "../app", "Lib/site-packages",
    "Lib/site-packages/win32", "Lib/site-packages/win32/lib", "Lib/site-packages/pythonwin",
)
HISTORY = "# previous: "
EXTENSION = "../extensions/"
APP_ROOT = Path(sys.executable).resolve().parent.parent


def canonical(name):
    return re.sub("[-_.]+", "-", name).lower()


def project_name(source):
    path = Path(source)
    if path.is_dir():
        project = path / "pyproject.toml"
        if project.is_file():
            return canonical(tomllib.loads(project.read_text(encoding="utf-8")).get("project", {}).get("name", ""))
        return ""
    if path.suffix.lower() == ".whl":
        return canonical(path.name.split("-", 1)[0])
    return canonical(source.split("==", 1)[0])


def manifest(active=(), previous=None):
    lines = list(BASE_PATHS)
    if previous is not None:
        lines.append(HISTORY + ",".join(previous))
    lines.extend(EXTENSION + value for value in active)
    return "\n".join(lines) + "\n"


def parse_manifest(contents):
    lines = contents.splitlines()
    rest = lines[len(BASE_PATHS):]
    previous = None
    if rest and rest[0].startswith(HISTORY):
        previous = list(filter(None, rest.pop(0)[len(HISTORY):].split(",")))
    active = [line.removeprefix(EXTENSION) for line in rest]
    if (any(not re.fullmatch("[a-f0-9]{32}", key) for key in active + (previous or []))
            or manifest(active, previous) != contents):
        raise ValueError("运行时路径已被手动修改。请先恢复原版 python315._pth，保留 extensions 备份。")
    return active, previous


def build_env(home, runtime):
    """Keep uv, npm and the build check out of user profiles and credential stores."""
    env = {key: os.environ[key] for key in (
        "SYSTEMROOT", "WINDIR", "SystemDrive", "COMSPEC", "PATHEXT", "PROCESSOR_ARCHITECTURE",
    ) if key in os.environ}
    for key in ("APPDATA", "LOCALAPPDATA", "HOME", "USERPROFILE", "TEMP", "TMP"):
        env[key] = str(home)
    system = Path(env.get("SYSTEMROOT", "C:/Windows"))
    env["PATH"] = os.pathsep.join(map(str, (runtime, system / "System32", system)))
    return env


def describe(site):
    from voice.plugins import BUILTINS, KINDS

    result = []
    for dist in distributions(path=[str(site)]):
        entries = []
        for ep in dist.entry_points:
            kind = ep.group.removeprefix("voice.v1.")
            if ep.group.startswith("voice.v1.") and kind in KINDS:
                if ep.name in BUILTINS.get(kind, {}):
                    raise ValueError(f"{kind}/{ep.name} 与内置引擎重名，未更改插件。")
                entries.append(f"{kind}/{ep.name}")
        if entries:
            result.append((dist.name, dist.version, entries))
    if len(result) != 1:
        raise ValueError("请安装一个注册了 voice.v1 入口的插件包。当前插件配置未更改。")
    return result[0]


def validate(sites):
    used = set()
    versions = {}
    for site in sites:
        _, _, entries = describe(site)
        for entry in entries:
            if entry in used:
                raise ValueError(f"插件入口 {entry} 重名，未更改插件。")
            used.add(entry)
        for dist in distributions(path=[str(site)]):
            name = canonical(dist.name)
            if versions.setdefault(name, dist.version) != dist.version:
                raise ValueError(f"已启用的插件要求不同版本的 {name}。请先更新依赖它的插件。")


@contextmanager
def writer(directory):
    import msvcrt

    directory.mkdir(exist_ok=True)
    with (directory / ".lock").open("a+b") as handle:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            raise RuntimeError("另一个窗口正在更新插件，请稍后重试。") from error
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


class Registry:
    def __init__(self, root=APP_ROOT):
        self.runtime = root / "runtime"
        self.path = self.runtime / "python315._pth"
        self.directory = root / "extensions"

    def read(self):
        return parse_manifest(self.path.read_text(encoding="utf-8"))

    def show(self):
        return [describe(self.directory / key) for key in self.read()[0]]

    @contextmanager
    def _stage(self, source, offline, *, index=False):
        path = Path(source)
        if not index and (path.is_file() or path.is_dir()):
            source = str(path.resolve())
        elif not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*(==[a-zA-Z0-9._+-]+)?", source):
            raise ValueError("请选择本地插件文件夹、.whl 文件或输入 PyPI 包名，可指定 ==版本。")
        key = uuid4().hex
        with tempfile.TemporaryDirectory(dir=self.directory) as work:
            site = Path(work) / "site"
            site.mkdir()
            # A uv target is empty by design. Supply the embedded runtime's package
            # metadata so even offline wheels can resolve dependencies already shipped.
            base = self.runtime / "Lib/site-packages"
            pins = Path(work) / "bundled.txt"
            # Resolve shared dependencies against the live environment. The replaced
            # plugin's own dependencies are free to move with it on upgrade.
            replacing = canonical(source.split("==", 1)[0]) if index else project_name(source)
            paths = [str(base)]
            for active in self.read()[0]:
                current = self.directory / active
                if canonical(describe(current)[0]) != replacing:
                    paths.append(str(current))
            pins.write_text("".join(
                f"{dist.name}=={dist.version}\n" for dist in distributions(path=paths)
            ), encoding="utf-8")
            seeds = []
            for info in base.glob("*.dist-info"):
                dest = site / info.name
                dest.mkdir()
                shutil.copyfile(info / "METADATA", dest / "METADATA")
                seeds.append(dest)
            argv = [
                self.runtime / "uv.exe", "--no-config", "--no-cache", "--no-python-downloads",
                "--no-progress", "pip", "install", "--python", self.runtime / "python.exe",
                "--target", site, "--keyring-provider", "disabled", "--no-sources", "--link-mode", "copy",
                "--constraint", pins,
            ]
            if offline:
                argv.append("--offline")
                if not index and path.is_file():
                    argv.extend(["--find-links", path.resolve().parent])
            proc = subprocess.run(
                [*argv, source], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", cwd=work,
                env=build_env(work, self.runtime), creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if proc.returncode:
                raise RuntimeError("安装失败，原配置仍然有效。\n" + proc.stdout[-2000:])
            for seed in seeds:
                seed.rename(Path(work) / seed.name)
            info = describe(site)
            if index and canonical(info[0]) != replacing:
                raise ValueError("插件包名与请求不符，未更改配置。")
            retained = [self.directory / item for item in self.read()[0]
                        if canonical(describe(self.directory / item)[0]) != canonical(info[0])]
            validate([*retained, site])
            installed = self.directory / key
            identity = site.stat()
            installed_path = self.directory.resolve() / key
            site.rename(installed)
            try:
                yield key, info
            except Exception:
                # Only roll back the exact directory we just moved. If another
                # owner changed the manifest or the path, preserve their files.
                with suppress(OSError, ValueError):
                    active, previous = self.read()
                    if (key not in active and key not in (previous or [])
                            and installed.resolve() == installed_path
                            and os.path.samestat(identity, installed.stat(follow_symlinks=False))):
                        installed.rename(site)
                raise

    def change(self, action, value=None, offline=False, index=False):
        with writer(self.directory), ExitStack() as transaction:
            active, previous = self.read()
            if action == "rollback":
                if previous is None:
                    raise ValueError("尚无可恢复的配置。")
                target = previous
            elif action in ("install", "remove"):
                if action == "install":
                    key, info = transaction.enter_context(self._stage(value, offline, index=index))
                    value = info[0]
                target = [item for item in active
                          if canonical(describe(self.directory / item)[0]) != canonical(value)]
                if action == "install":
                    target.append(key)
                elif active == target:
                    raise ValueError(f"未安装 {value}。")
            else:
                raise ValueError("未知操作。")
            validate([self.directory / key for key in target])
            # The previous selection travels with the path list so a crash cannot split the two.
            with tempfile.TemporaryDirectory(dir=self.runtime) as temporary:
                proposal = Path(temporary) / self.path.name
                proposal.write_text(manifest(target, active), encoding="utf-8", newline="\n")
                for attempt in range(4):
                    try:
                        proposal.replace(self.path)
                        break
                    except PermissionError:
                        if attempt == 3:
                            raise
                        time.sleep(0.05 * (attempt + 1))


def manager_window():
    from PySide6.QtCore import QProcess
    from PySide6.QtWidgets import (
        QCheckBox, QFileDialog, QHBoxLayout, QInputDialog, QLabel, QListWidget, QMessageBox,
        QPushButton, QVBoxLayout, QWidget,
    )
    from voice.widgets import make_icon

    class Manager(QWidget):
        def __init__(self):
            super().__init__()
            self.setWindowTitle("Voice · 插件")
            self.setWindowIcon(make_icon())
            self.resize(620, 360)
            layout = QVBoxLayout(self)
            layout.setContentsMargins(22, 20, 22, 20)
            layout.setSpacing(12)
            note = QLabel("安装或更新后，完全退出 Voice（包括托盘），再重新打开。\n"
                          "插件和构建脚本会以你的用户身份运行。请只选择可信来源。")
            note.setWordWrap(True)
            layout.addWidget(note)
            self.list = QListWidget()
            layout.addWidget(self.list)
            self.offline = QCheckBox("离线安装（仅使用本机文件）")
            layout.addWidget(self.offline)
            row = QHBoxLayout()
            self.buttons = []
            for title, callback in (
                ("插件文件夹…", self.folder), ("Wheel 文件…", self.wheel), ("PyPI…", self.index),
                ("卸载", self.remove), ("恢复上次配置", self.restore),
            ):
                button = QPushButton(title)
                button.clicked.connect(callback)
                self.buttons.append(button)
                row.addWidget(button)
            layout.addLayout(row)
            self.status = QLabel()
            self.status.setWordWrap(True)
            layout.addWidget(self.status)
            self.task = QProcess(self)
            self.task.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
            self.task.finished.connect(self.finished)
            self.task.errorOccurred.connect(self.failed)
            self.refresh()

        def refresh(self):
            self.list.clear()
            self.items = []
            try:
                self.items = Registry().show()
                for name, version, entries in self.items:
                    self.list.addItem(f"{name}  {version}    ·    {', '.join(entries)}")
                self.status.setText("安装同名包即可更新。卸载后保留本地备份。")
            except Exception as error:
                self.status.setText(str(error))

        def folder(self):
            self.install(QFileDialog.getExistingDirectory(self, "选择含 pyproject.toml 的插件文件夹"))

        def wheel(self):
            path, _ = QFileDialog.getOpenFileName(self, "安装插件", "", "Python Wheel (*.whl)")
            self.install(path)

        def index(self):
            name, ok = QInputDialog.getText(self, "从 PyPI 安装或更新", "输入包名，可指定 ==版本")
            if ok:
                self.install(name.strip(), index=True)

        def install(self, source, *, index=False):
            if not source:
                return
            network = "仅使用本机文件。" if self.offline.isChecked() else "将按需从网络获取依赖。"
            answer = QMessageBox.question(
                self, "信任此插件？", f"{source}\n\n{network}安装会运行第三方代码，并更新同名插件。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
            if answer == QMessageBox.StandardButton.Yes:
                flags = ["--index"] if index else []
                if self.offline.isChecked():
                    flags.append("--offline")
                self.start("install", *flags, "--", source)

        def remove(self):
            row = self.list.currentRow()
            if row < 0:
                self.status.setText("请先选择要卸载的插件。")
                return
            name = self.items[row][0]
            if QMessageBox.question(self, "卸载插件", f"卸载 {name} 并保留本地备份？") == QMessageBox.StandardButton.Yes:
                self.start("remove", name)

        def restore(self):
            self.start("rollback")

        def start(self, *args):
            for button in self.buttons:
                button.setEnabled(False)
            self.status.setText("正在处理，请稍候…")
            self.task.start(sys.executable, ["-B", "-X", "utf8", "-m", "package_plugins", *args])

        def failed(self, reason):
            if reason == QProcess.ProcessError.FailedToStart:
                self.finished(1)

        def finished(self, code):
            for button in self.buttons:
                button.setEnabled(True)
            self.refresh()
            if code:
                detail = bytes(self.task.readAllStandardOutput()).decode("utf-8", "replace")
                QMessageBox.warning(self, "插件操作失败", detail or "无法运行插件管理器，请检查文件是否完整。")
            else:
                self.status.setText("配置已更新。完全退出 Voice 后重新启动即可生效。")

        def closeEvent(self, event):
            if self.task.state() != QProcess.ProcessState.NotRunning:
                self.status.setText("正在更新，请等待操作完成再关闭窗口。")
                event.ignore()
            else:
                event.accept()

    return Manager()


def main():
    if len(sys.argv) == 1:
        from PySide6.QtWidgets import QApplication

        app = QApplication(sys.argv)
        window = manager_window()
        window.show()
        return app.exec()
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="action", required=True)
    install = commands.add_parser("install")
    install.add_argument("value")
    install.add_argument("--offline", action="store_true")
    install.add_argument("--index", action="store_true", help="Interpret the name as a PyPI package only")
    commands.add_parser("remove").add_argument("value")
    commands.add_parser("rollback")
    commands.add_parser("list")
    args = parser.parse_args()
    registry = Registry()
    try:
        if args.action == "list":
            for name, version, entries in registry.show():
                print(name, version, *entries)
        else:
            registry.change(**vars(args))
    except Exception as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
