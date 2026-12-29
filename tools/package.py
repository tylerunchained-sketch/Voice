"""Build and test a clean Voice distribution for Windows x64. Requires Python 3.12+."""
import argparse
from email.parser import BytesParser
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from urllib.request import urlopen
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED, ZIP_STORED

if __package__:
    from . import package_lock as lock, package_plugins as plugins
else:
    import package_lock as lock
    import package_plugins as plugins


TOOLS = Path(__file__).resolve().parent
PROJECT = TOOLS.parent
PY_VERSION, PY_DIGEST = lock.PYTHON
NODE_VERSION, NODE_DIGEST = lock.NODE
PY_URL = f"https://www.python.org/ftp/python/{PY_VERSION}/python-{PY_VERSION}-embed-amd64.zip"
NODE_NAME = f"node-v{NODE_VERSION}-win-x64"
NODE_URL = f"https://nodejs.org/dist/v{NODE_VERSION}/{NODE_NAME}.zip"
GUI_LAUNCHERS = {"Voice": "voice", "Plugins": "package_plugins", "Upgrade": "voice.upgrade_ui"}


def sha(file):
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fetch_wheels(cache, work, offline, *, extensions=False):
    missing = {}
    groups = [("wheels", lock.WHEELS), ("build_wheels", lock.BUILD_WHEELS)]
    if extensions:
        groups.append(("extension_wheels", lock.EXTENSION_WHEELS))
    for folder, wheels in groups:
        for name, digest in wheels.items():
            path = cache / folder / name
            if path.exists() or offline:
                fetch(path, None, digest, True)
            else:
                missing[name] = (path, digest)
    if not missing:
        return
    with tempfile.TemporaryDirectory(dir=work) as home:
        requirements = Path(home) / "wheels.txt"
        lines = []
        for name, (_, digest) in missing.items():
            project, version, *_ = name.split("-")
            lines.append(f"{project}=={version} --hash=sha256:{digest}\n")
        requirements.write_text("".join(lines), encoding="ascii")
        env = plugins.build_env(home, Path(sys.executable).parent)
        env["PIP_CONFIG_FILE"] = os.devnull
        subprocess.run([
            sys.executable, "-B", "-I", "-m", "pip", "--disable-pip-version-check", "--no-input",
            "--no-cache-dir", "download", "--dest", home, "--require-hashes", "--no-deps",
            "--index-url", "https://pypi.org/simple", "--platform", "win_amd64",
            "--implementation", "cp", "--python-version", "3.15", "--only-binary=:all:",
            "--abi", "cp315", "--abi", "abi3", "--abi", "none", "-r", requirements,
        ], cwd=home, env=env, check=True)
        for name, (target, digest) in missing.items():
            file = fetch(Path(home) / name, None, digest, True)
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=target.parent) as out:
                pending = Path(out) / name
                shutil.copyfile(file, pending)
                if sha(pending) != digest:
                    raise ValueError(f"Incomplete cached wheel: {name}")
                pending.replace(target)


def fetch(path, url, expected, offline):
    if not path.is_file():
        if offline:
            raise FileNotFoundError(f"Missing cached file: {path.name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        print("Downloading", path.name, flush=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as work:
            target = Path(work) / path.name
            with urlopen(url, timeout=120) as stream, target.open("wb") as out:
                shutil.copyfileobj(stream, out)
            if sha(target) != expected:
                raise ValueError(f"SHA-256 mismatch: {path.name}")
            target.replace(path)
    if sha(path) != expected:
        raise ValueError(f"SHA-256 mismatch in cache: {path.name}. Move the bad file aside and retry.")
    return path


def safe_name(name):
    path = PurePosixPath(name)
    if not path.parts or ".." in path.parts or path.is_absolute() or any(s in name for s in ("\\", ":")):
        raise ValueError(f"Unexpected archive member: {name}")
    return path


def keep_wheel_file(name):
    path = safe_name(name)
    parts = path.parts
    if parts[0].endswith(".dist-info"):
        return path.name != "RECORD"
    if (parts[0].endswith(".data") or path.suffix in {".pyc", ".exe", ".pth", ".chm", ".lib"}
            or {"__pycache__", "test", "tests", "demos", "samples", "HTML"}.intersection(parts)):
        return False
    if parts[0] == "PySide6":
        # Only Qt Base, SVG and Image Formats. No Designer, QML, PDF, Chromium or developer tools.
        if len(parts) == 2:
            return (path.suffix == ".py" or path.name == "pyside6.abi3.dll"
                    or (path.suffix == ".dll" and path.name.startswith(("msvc", "vcruntime", "concrt")))
                    or re.fullmatch(r"Qt(Core|Widgets|Gui|Network)\.pyd", path.name) is not None
                    or re.fullmatch(r"Qt6(Core|Widgets|Gui|Svg|OpenGL|Network|PrintSupport)\.dll", path.name)
                    is not None)
        return (parts[1] == "support" or (parts[1] == "plugins" and parts[2] in {
            "platforms", "styles", "imageformats", "iconengines",
        } and path.name != "qpdf.dll"))
    if parts[0] == "_sounddevice_data":
        return path.name in ("__init__.py", "README.md", "libportaudio64bit.dll")
    return True


def unpack_wheel(file, runtime):
    site = runtime / "Lib/site-packages"
    with ZipFile(file) as wheel:
        metadata = next(name for name in wheel.namelist() if name.endswith(".dist-info/METADATA"))
        info = BytesParser().parsebytes(wheel.read(metadata))
        notices = []
        if info["Name"] == "uv":
            uv = next(name for name in wheel.namelist() if name.endswith(".data/scripts/uv.exe"))
            (runtime / "uv.exe").write_bytes(wheel.read(uv))
        for item in wheel.infolist():
            if item.is_dir() or not keep_wheel_file(item.filename):
                continue
            wheel.extract(item, site)
            if Path(item.filename).name.lower().startswith(("licen", "copying", "notice", "copyright")):
                notices.append("runtime/Lib/site-packages/" + item.filename)
            if item.filename.startswith("pywin32_system32/") and item.filename.endswith(".dll"):
                shutil.copyfile(site / item.filename, runtime / Path(item.filename).name)
    name = plugins.canonical(info["Name"])
    additional = {
        "sherpa-onnx-core": ["Sherpa-ONNX.txt", "ONNXRuntime-license.txt", "ONNXRuntime-notices.txt"],
        "sounddevice": ["PortAudio-license.txt"],
        "pypinyin": ["pinyin-data.txt", "phrase-pinyin-data.txt"],
        "pyside6-essentials": ["LGPL-3.0.txt", "GPL-3.0.txt"],
        "shiboken6": ["LGPL-3.0.txt", "GPL-3.0.txt"],
    }
    notices.extend("licenses/" + file for file in additional.get(name, []))
    if not notices:
        raise ValueError(f"No license text for {name}")
    license_name = {
        "segno": "BSD-3-Clause",
        "sherpa-onnx": "Apache-2.0", "sherpa-onnx-core": "Apache-2.0",
        "pyside6-essentials": "LGPL-3.0-only", "scipy": "BSD-3-Clause + bundled notices",
        "shiboken6": "LGPL-3.0-only", "opencc-python-reimplemented": "Apache-2.0",
    }.get(name) or info["License-Expression"] or info["License"]
    return dict(name=info["Name"], version=info["Version"], wheel=file.name, sha256=lock.WHEELS[file.name],
                source=f"https://pypi.org/project/{info['Name']}/{info['Version']}/",
                license=license_name.splitlines()[0] if license_name else "See distribution license",
                metadata="runtime/Lib/site-packages/" + metadata, notices=notices)


def python_runtime(target, cache, offline):
    runtime = target / "runtime"
    with ZipFile(fetch(cache / "embed.zip", PY_URL, PY_DIGEST, offline)) as archive:
        archive.extractall(runtime)
    (runtime / "python315._pth").write_text(plugins.manifest(), encoding="utf-8", newline="\n")
    packages = []
    for name, digest in lock.WHEELS.items():
        packages.append(unpack_wheel(fetch(cache / "wheels" / name, None, digest, True), runtime))
    return packages


def discord_bridge(target, cache, work, offline):
    source = PROJECT / "voice/bridge"
    bridge = target / "app/voice/bridge"
    bridge.mkdir(parents=True)
    for name in lock.BRIDGE:
        shutil.copyfile(source / name, bridge / name)
    packages = json.loads((bridge / "package-lock.json").read_text(encoding="utf-8"))["packages"]
    for name, item in packages.items():
        if name and (not item.get("resolved", "").startswith("https://registry.npmjs.org/")
                     or not item.get("integrity", "").startswith("sha512-")):
            raise ValueError(f"Unpinned npm dependency: {name}")
    tool = work / NODE_NAME
    with ZipFile(fetch(cache / "node.zip", NODE_URL, NODE_DIGEST, offline)) as archive:
        for name in archive.namelist():
            if name.startswith(f"{NODE_NAME}/node_modules/npm/") or name == f"{NODE_NAME}/node.exe":
                archive.extract(name, work)
        (bridge / "LICENSE-node.txt").write_bytes(archive.read(f"{NODE_NAME}/LICENSE"))
    home = work / "npm-home"
    home.mkdir()
    npm = tool / "node_modules/npm/bin/npm-cli.js"
    subprocess.run([
        tool / "node.exe", npm, "ci", "--ignore-scripts", "--no-update-notifier",
        "--no-audit", "--no-fund", "--no-progress", "--no-bin-links", "--omit=dev",
        "--cache", cache / "npm", *(["--offline"] if offline else []),
    ], cwd=bridge, env=plugins.build_env(home, tool), check=True)
    shutil.copyfile(tool / "node.exe", bridge / "node.exe")
    # The npm tarball includes the MIT wrapper license, but not the embedded codec notices.
    shutil.copyfile(source / "NOTICE-SILK.txt", bridge / "node_modules/silk-wasm/NOTICE-SILK.txt")
    (bridge / "node_modules/.package-lock.json").unlink(missing_ok=True)
    report = []
    for name, item in packages.items():
        if not name or not (bridge / name).is_dir():
            continue
        files = [f.name for f in (bridge / name).iterdir()
                 if f.name.lower().startswith(("license", "licence", "copying", "notice"))]
        if name.startswith(("node_modules/@sapphire/", "node_modules/@snazzah/")) and not files:
            files = ["Sapphire.txt"] if "@sapphire/" in name else ["Davey.txt"]
            shutil.copyfile(target / "licenses" / files[0], bridge / name / files[0])
        if not files:
            raise ValueError(f"No npm license for {name}")
        report.append(dict(path=name, files=files, **{key: item[key] for key in (
            "version", "license", "resolved", "integrity",
        )}))
    return report


def notices(target, cache, offline):
    notices = target / "licenses"
    notices.mkdir()
    for name, (url, digest) in lock.NOTICES.items():
        shutil.copyfile(fetch(cache / "external" / name, url, digest, offline), notices / name)
    for name, (url, digest) in lock.QT_SOURCES.items():
        source = fetch(cache / "sources" / name, url, digest, offline)
        module = name.split("-everywhere-")[0]
        with tarfile.open(source, "r|xz") as contents:
            for member in contents:
                path = safe_name(member.name)
                if not member.isfile() or "examples" in path.parts or "tests" in path.parts:
                    continue
                if (path.name == "qt_attribution.json" or "LICENSES" in path.parts
                        or path.name.lower().startswith(("license", "copying", "copyright", "notice"))):
                    out = notices / module / Path(*path.parts[1:])
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_bytes(contents.extractfile(member).read())
    (notices / "README.txt").write_text(
        "Voice is MIT licensed. This does not relicense third-party code.\n"
        "See THIRD_PARTY.json for versions, hashes, upstream sources and license locations.\n"
        "Python: runtime/LICENSE.txt. Wheel notices are alongside each .dist-info/METADATA.\n"
        "Node.js: app/voice/bridge/LICENSE-node.txt. npm notices are in each module directory.\n"
        "Additional notices here cover PortAudio, ONNX Runtime, sherpa-onnx, Opus, Davey and Sapphire.\n"
        "OpenCC dictionary attribution: runtime/Lib/site-packages/opencc/NOTICE.txt. See also the OpenCC\n"
        "and pypinyin wheel licenses, plus pinyin-data.txt and phrase-pinyin-data.txt in this directory.\n"
        "Voice dynamically loads unmodified Qt, PySide6 and Shiboken6 under LGPLv3. See LGPL-3.0.txt\n"
        "and GPL-3.0.txt. Corresponding sources are in the accompanying Voice-Qt-sources archive.\n"
        "The shared libraries can be replaced under runtime/Lib/site-packages/PySide6 and shiboken6.\n"
        "Modification and reverse engineering for debugging such modifications are permitted.\n"
        "LicenseRef-Qt-Commercial.txt is upstream information, not a commercial license grant.\n",
        encoding="utf-8", newline="\n",
    )


def run_python(target, home, *args, cwd=None):
    runtime = target / "runtime"
    env = plugins.build_env(home, runtime)
    env["QT_QPA_PLATFORM"] = "offscreen"
    return subprocess.run([runtime / "python.exe", "-B", "-X", "utf8", *args],
                          env=env, cwd=cwd or home, check=True, timeout=90)


def launchers(target, work, version):
    icon = work / "voice.ico"
    run_python(target, work, "-c", (
        "from PySide6.QtWidgets import QApplication; from voice.widgets import make_icon; "
        "import sys; app = QApplication([]); assert make_icon().pixmap(64, 64).save(sys.argv[1], 'ICO')"
    ), icon)
    compiler = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    version_file = work / "AssemblyVersion.cs"
    numeric = re.match(r"[0-9]+\.[0-9]+\.[0-9]+", version)[0]
    version_file.write_text(
        f'[assembly: System.Reflection.AssemblyVersion("{numeric}.0")]\n'
        f'[assembly: System.Reflection.AssemblyInformationalVersion("{version}")]\n', encoding="ascii",
    )
    for name in (*GUI_LAUNCHERS, "VoiceCtl"):
        cli = name == "VoiceCtl"
        subprocess.run([
            compiler, "/nologo", "/target:exe" if cli else "/target:winexe", "/optimize+", "/platform:x64", "/codepage:65001",
            "/reference:System.Windows.Forms.dll", f"/win32icon:{icon}", f"/out:{target / name}.exe",
            f"/define:{name.upper()}", TOOLS / ("ControlLauncher.cs" if cli else "Launcher.cs"), version_file,
        ], cwd=work, env=plugins.build_env(work, compiler.parent), check=True)


def demo_plugin(target, cache, work):
    example = target / "examples" / "voice_demo"
    example.mkdir(parents=True)
    for name in ("LICENSE", "README.md", "pyproject.toml", "voice_demo.py"):
        shutil.copyfile(PROJECT / "examples/voice_demo" / name, example / name)
    channel = target / "examples/channel"
    channel.mkdir()
    for name in ("pyproject.toml", "voice_room.py"):
        shutil.copyfile(PROJECT / "examples/channel" / name, channel / name)
    vosk = target / "examples/vosk"
    vosk.mkdir()
    for name in ("pyproject.toml", "voice_vosk.py"):
        shutil.copyfile(PROJECT / "examples/vosk" / name, vosk / name)
    # Keep generated egg-info and build outputs outside both source trees.
    source = work / "example-source"
    shutil.copytree(example, source)
    wheels = work / "build-backend"
    wheels.mkdir()
    for name, digest in lock.BUILD_WHEELS.items():
        shutil.copyfile(fetch(cache / "build_wheels" / name, None, digest, True), wheels / name)
    runtime = target / "runtime"
    env = plugins.build_env(work, runtime)
    env["SOURCE_DATE_EPOCH"] = "1704067200"
    subprocess.run([
        runtime / "uv.exe", "--no-config", "--no-cache", "--no-python-downloads", "--offline",
        "build", "--wheel", "--no-index", "--find-links", wheels, "--no-build-logs",
        "--python", runtime / "python.exe", "--out-dir", work / "built", source,
    ], cwd=work, env=env, check=True)
    wheel, = (work / "built").glob("*.whl")
    shutil.copyfile(wheel, example / wheel.name)


def addon_wheel(target, work, slug, files, *, readme=False, output=None):
    """Build only reviewed sources, outside the default Python search path."""
    module = "voice_" + slug.replace("-", "_")
    source = PROJECT / "extensions" / slug.replace("-", "_")
    staged = work / (slug + "-source")
    staged.mkdir()
    output = output or target / "addons" / slug
    output.mkdir(parents=True)
    for name in ("pyproject.toml", "LICENSE"):
        shutil.copyfile(source / name, staged / name)
    if readme:
        for dest in (staged, output):
            shutil.copyfile(source / "README.md", dest / "README.md")
    for name in files:
        path = staged / module / name
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / module / name, path)
    runtime = target / "runtime"
    built = work / ("built-" + slug)
    env = plugins.build_env(work, runtime)
    env["SOURCE_DATE_EPOCH"] = "1704067200"
    subprocess.run([
        runtime / "uv.exe", "--no-config", "--no-cache", "--no-python-downloads", "--offline",
        "build", "--wheel", "--no-index", "--find-links", work / "build-backend", "--no-build-logs",
        "--python", runtime / "python.exe", "--out-dir", built, staged,
    ], cwd=work, env=env, check=True)
    wheel, = built.glob(f"{module}-*-py3-none-any.whl")
    with ZipFile(wheel) as package:
        expected = {f"{module}/{name}" for name in files}
        info = wheel.name.removesuffix("-py3-none-any.whl") + ".dist-info/"
        names = [name for name in package.namelist() if not name.startswith(info)]
        if set(names) != expected or len(names) != len(expected):
            raise RuntimeError(f"Unexpected {slug} wheel contents")
        for name in package.namelist():
            data = package.read(name)
            audit_member(name, data, [str(work).encode(), str(PROJECT).encode()])
            if name in expected and data != (source / name).read_bytes():
                raise RuntimeError(f"Changed {slug} wheel file: {name}")
    shutil.copyfile(wheel, output / wheel.name)
    return output / wheel.name


def companion(target, cache, work, offline):
    """Keep the extension, dependencies and notices wholly outside the Voice ZIP."""
    folder = work / "Voice-Companion"
    output = folder / "wheels"
    wheel = addon_wheel(target, work, "companion", lock.COMPANION_FILES, output=output)
    source = PROJECT / "extensions/companion"
    shutil.copyfile(source / "LICENSE", folder / "LICENSE")
    licenses = folder / "licenses"
    licenses.mkdir()
    for name, checksum in lock.EXTENSION_WHEELS.items():
        path = fetch(cache / "extension_wheels" / name, None, checksum, True)
        shutil.copyfile(path, output / name)
        with ZipFile(path) as package:
            entries = [n for n in package.namelist() if ".dist-info/licenses/" in n and not n.endswith("/")]
            if not entries:
                raise RuntimeError(f"No license found for {name}")
            for member in entries:
                dest = licenses / name.split("-")[0] / safe_name(member.split(".dist-info/licenses/", 1)[1])
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(package.read(member))

    browser = folder / "browser"
    browser.mkdir()
    for name in ("package.json", "package-lock.json"):
        shutil.copyfile(source / "browser" / name, browser / name)
    packages = json.loads((browser / "package-lock.json").read_text(encoding="utf8"))["packages"]
    if set(packages) != {"", "node_modules/playwright-core"}:
        raise RuntimeError("Unexpected reader packages")
    item = packages["node_modules/playwright-core"]
    if (not item["resolved"].startswith("https://registry.npmjs.org/playwright-core/-/")
            or not item["integrity"].startswith("sha512-")):
        raise RuntimeError("Missing reader package integrity")
    tool = work / NODE_NAME
    subprocess.run([
        tool / "node.exe", tool / "node_modules/npm/bin/npm-cli.js", "ci", "--ignore-scripts",
        "--no-update-notifier", "--no-audit", "--no-fund", "--no-progress", "--no-bin-links", "--omit=dev",
        "--cache", cache / "npm", *(["--offline"] if offline else []),
    ], cwd=browser, env=plugins.build_env(work / "npm-home", tool), check=True)
    (browser / "node_modules/.package-lock.json").unlink(missing_ok=True)
    for name in ("LICENSE", "NOTICE", "ThirdPartyNotices.txt"):
        shutil.copyfile(browser / "node_modules/playwright-core" / name, licenses / ("playwright-" + name))
    version = wheel.name.split("-")[1]
    manifest = dict(package=wheel.name, version=version, license="MIT", sha256=sha(wheel),
                    python=lock.EXTENSION_WHEELS, browser=item, notices="licenses")
    (folder / "THIRD_PARTY.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                                             encoding="utf-8", newline="\n")
    expected = inventory(folder, work)
    archive = work / f"Voice-Companion-{version}-windows-x64.voiceaddon"
    zip_files(archive, folder.name, {name: folder / name for name in [*expected, "SHA256SUMS"]})
    return archive, dict(version=version, sha256=sha(archive))


def agent_instructions(docs):
    """Rebase local document links when moving the quickstart up to the app root."""
    guide = (docs / "agent-quickstart.md").read_text(encoding="utf-8")
    return re.sub(r"\]\((?=[\w.-]+\.md(?:[#)]))", "](docs/", guide)


def stage_application(target):
    source = PROJECT / "voice"
    package = target / "app/voice"
    package.mkdir(parents=True)
    for module in lock.APPLICATION:
        file = source / (module + ".py")
        shutil.copyfile(file, package / file.name)
    for name in lock.ENGINE_CONFIGS:
        shutil.copyfile(source / name, package / name)
    for skill in lock.SKILLS:
        dest = package / "skills" / skill
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / "skills" / skill, dest)
    for name in ("package_plugins.py", "package_check.py"):
        shutil.copyfile(TOOLS / name, target / "app" / name)
    for name in ("LICENSE", "README.md"):
        shutil.copyfile(PROJECT / name, target / name)
    docs = target / "docs"
    docs.mkdir()
    for name in lock.DOCUMENTATION:
        guide = (PROJECT / "docs" / name).read_text(encoding="utf-8")
        dest = docs / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        guide = guide.replace("](../extensions/ming_tiny/README.md", "](../addons/ming-tiny/README.md")
        dest.write_text(guide.replace("](../voice/", "](../app/voice/"), encoding="utf-8", newline="\n")
    # End users and their agents need operating instructions, not repository development rules.
    (target / "AGENTS.md").write_text(agent_instructions(docs), encoding="utf-8", newline="\n")
    (target / "tools").mkdir()
    shutil.copyfile(TOOLS / "check_plugin.py", target / "tools" / "check_plugin.py")


def stage(target, cache, work, offline, version):
    print("Preparing clean runtime and application", flush=True)
    stage_application(target)
    fetch_wheels(cache, work, offline, extensions=True)
    wheels = python_runtime(target, cache, offline)
    launchers(target, work, version)
    demo_plugin(target, cache, work)
    print("Collecting licenses and installing the locked Discord and QQ bridges", flush=True)
    notices(target, cache, offline)
    npm = discord_bridge(target, cache, work, offline)
    archive, addon = companion(target, cache, work, offline)
    ming = addon_wheel(target, work, "ming-tiny", lock.MING_TINY_FILES, readme=True)
    (target / "addons/catalog.json").write_text(json.dumps({"companion": addon}, indent=2) + "\n",
                                               encoding="utf-8", newline="\n")
    manifest = {
        "optional_ming_tiny": dict(package=ming.name, sha256=sha(ming), license="MIT"),
        "Voice": {"version": version, "license": "MIT"},
        "CPython": {"version": PY_VERSION, "url": PY_URL, "sha256": PY_DIGEST},
        "Node.js": {"version": NODE_VERSION, "url": NODE_URL, "sha256": NODE_DIGEST},
        "python_packages": wheels, "node_modules": npm,
        "supplemental_notices": lock.NOTICES, "corresponding_sources": lock.QT_SOURCES,
    }
    (target / "THIRD_PARTY.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                                             encoding="utf-8", newline="\n")
    return archive


BANNED = {
    ".pyc", ".log", ".ini", ".wav", ".flac", ".mp3", ".ogg", ".opus", ".mp4", ".m4a", ".sqlite",
    ".sqlite3", ".db", ".onnx", ".safetensors", ".pt", ".pth", ".ckpt", ".gguf", ".bin", ".key",
    ".pfx", ".p12", ".kdbx", ".pem", ".dmp", ".pdb",
}


def audit_member(name, data, private):
    path = safe_name(name)
    if (path.suffix.lower() in BANNED and name != "runtime/Lib/site-packages/certifi/cacert.pem"
            or path.name.lower().startswith(".env")
            or ".log." in path.name.lower()
            or path.name.lower() in {"config.json", ".npmrc", "pip.ini", "direct_url.json", "voice.profile", "voice.home"}
            or {".git", ".venv", "__pycache__", "recordings", "models", ".cache"} & {s.lower() for s in path.parts}):
        raise ValueError(f"Unexpected file in the portable distribution: {name}")
    folded = data.lower()
    if any(needle.lower() in folded for needle in private):
        raise ValueError(f"Local path or identifier in {name}")


def inventory(target, work):
    paths = {str(PROJECT), str(work), os.environ["USERPROFILE"], str(Path.home())}
    paths |= {p.replace("\\", "/") for p in paths} | {p.replace("\\", "\\\\") for p in paths}
    private = [value.encode(encoding) for value in paths if len(value) > 4 for encoding in ("utf-8", "utf-16-le")]
    report = {}
    for file in sorted(target.rglob("*")):
        if not file.is_file():
            continue
        name = file.relative_to(target).as_posix()
        data = file.read_bytes()
        audit_member(name, data, private)
        report[name] = hashlib.sha256(data).hexdigest()
    (target / "SHA256SUMS").write_text("".join(f"{digest}  {name}\n" for name, digest in report.items()),
                                      encoding="utf-8", newline="\n")
    return report


def zip_files(zip_path, root, files, compress=True):
    with ZipFile(zip_path, "w") as archive:
        for name in sorted(files):
            entry = ZipInfo(root + "/" + name)
            entry.compress_type = ZIP_DEFLATED if compress else ZIP_STORED
            archive.writestr(entry, files[name].read_bytes(), compresslevel=6)


def publish_local(file, output):
    digest = sha(file)
    dest = output / f"{file.stem}-{digest[:12]}{file.suffix}"
    if not dest.exists():
        with dest.open("xb") as out, file.open("rb") as source:
            shutil.copyfileobj(source, out)
    if sha(dest) != digest:
        raise ValueError(f"Existing output differs: {dest}")
    sidecar = dest.with_suffix(dest.suffix + ".sha256")
    if not sidecar.exists():
        with sidecar.open("x", encoding="ascii", newline="\n") as out:
            out.write(f"{digest}  {dest.name}\n")
    if sidecar.read_text(encoding="ascii") != f"{digest}  {dest.name}\n":
        raise ValueError(f"Checksum sidecar differs: {sidecar}")
    print(f"{dest}  SHA-256 {digest}", flush=True)


def smoke_plugin(target, home):
    """Exercise real uv, entry-point discovery, update, removal and rollback without network access."""
    def wheel(version):
        path = home / f"portable_probe-{version}-py3-none-any.whl"
        meta = f"portable_probe-{version}.dist-info/"
        with ZipFile(path, "w") as out:
            out.writestr("portable_probe.py", f"def factory(): return '{version}'\n")
            out.writestr(meta + "METADATA",
                         f"Metadata-Version: 2.1\nName: portable-probe\nVersion: {version}\nRequires-Dist: numpy\n")
            out.writestr(meta + "WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
            out.writestr(meta + "entry_points.txt", "[voice.v1.agent]\nprobe = portable_probe:factory\n")
            out.writestr(meta + "RECORD", "".join(f"{name},,\n" for name in [*out.namelist(), meta + "RECORD"]))
        return path

    def change(*args):
        run_python(target, home, "-m", "package_plugins", *args)

    def probe(version):
        run_python(target, home, "-c",
                   f"from voice.plugins import load; assert load('agent', 'probe') == '{version}'")

    demo, = (target / "examples/voice_demo").glob("*.whl")
    change("install", demo, "--offline")
    run_python(target, home, "-c", "from voice.plugins import load; load('agent', 'demo-count')")
    run_python(target, home, target / "tools/check_plugin.py", "agent", "demo-count", "--text", "Voice 123")
    for version in ("1.0", "1.1"):
        change("install", wheel(version), "--offline")
        probe(version)
    change("rollback")
    probe("1.0")
    change("remove", "portable-probe")
    run_python(target, home, "-c", "from voice.plugins import names; assert 'probe' not in names('agent')")
    change("rollback")
    probe("1.0")


def check_controller(target, home, addon):
    """The console companion and the GUI must bind to the same isolated profile."""
    marker = target / "Voice.profile"
    if marker.exists():
        raise RuntimeError("Release contains a preselected user profile")
    marker.write_text("packaging-check\n", encoding="ascii")
    env = plugins.build_env(home, target / "runtime")

    def control(*args, patch=None, reject=False):
        result = subprocess.run([target / "VoiceCtl.exe", *args], cwd=home, env=env, timeout=45,
                                input=json.dumps(patch, ensure_ascii=False).encode("utf8") if patch else b"",
                                capture_output=True)
        data = json.loads(result.stdout)
        if bool(result.returncode) != reject or data["ok"] != (not reject):
            raise RuntimeError(data.get("error") or "Unexpected VoiceCtl result")
        return data

    try:
        if (target / "AGENTS.md").read_text(encoding="utf-8") != agent_instructions(target / "docs"):
            raise RuntimeError("Agent instructions were not included")
        first = control("list")
        defaults = {
            "engines": dict(tts="", asr="", agent="", channel=""),
            "desktop": dict(hotkey=True, hold=False, direct=False, auto_connect_discord=False,
                            preload_asr=False, preload_tts=False),
        }
        for group, expected in defaults.items():
            if control("get", group, *expected)["values"] != expected:
                raise RuntimeError(f"Unexpected fresh installation defaults in {group}")
        if first["profile"] != "packaging-check" or "tts.breeze" not in first["groups"]:
            raise RuntimeError("VoiceCtl did not select its own profile")
        sample = 'a "quoted" 中文 path' + "\\"
        patch = {"tts.breeze": {"top_k": 42, "ref_text": sample}}
        check = control("apply", "-", "--dry-run", patch=patch)
        if not check["dry_run"] or control("get", "tts.breeze", "top_k")["values"]["top_k"] != 50:
            raise RuntimeError("Dry run changed a setting")
        result = control("apply", "-", "--if-revision", first["revision"], patch=patch)
        if control("get", "tts.breeze", "ref_text", "top_k")["values"] != patch["tts.breeze"]:
            raise RuntimeError("VoiceCtl pipe lost settings")
        control("undo", result["undo_id"])
        control("set", "t3", "launcher=" + sample)
        if control("get", "t3", "launcher")["values"]["launcher"] != sample:
            raise RuntimeError("VoiceCtl command argument quoting failed")
        location = home / "VoiceFramework/Profiles/Voice-packaging-check.ini"
        if not location.is_file() or control("get", "tts.breeze", "top_k")["values"]["top_k"] != 50:
            raise RuntimeError("VoiceCtl rollback or profile isolation failed")
        catalog = control("plugins", "list")
        descriptor = catalog["standalone"]["companion"]
        digest = sha(addon)
        if ({"extension.companion", "tts.ming-tiny"}.intersection(first["groups"])
                or catalog["bundled"] != ["ming-tiny"]
                or descriptor["sha256"] != digest
                or descriptor["filename"] != f"{addon.stem}-{digest[:12]}{addon.suffix}"
                or (target / "addons/companion").exists() or (target / "licenses/companion").exists()):
            raise RuntimeError("Unexpected extension in the default profile")
        if control("guide", "--asr", "Qwen3-ASR", "--tts", "MeloTTS")["guide_version"] != 1:
            raise RuntimeError("Missing model guide")
        run_python(target, home, "-c", (
            "from importlib.util import find_spec; "
            "assert not any(find_spec(name) for name in ('voice_companion', 'PIL', 'pypdfium2', 'tzdata'))"
        ))
        for command, engine in (("tts-skill", "breeze"), ("asr-skill", "omni_30b")):
            skill = control(command, engine)
            if not skill.get("skill") or not control(command, engine, "--known", skill["revision"]).get("unchanged"):
                raise RuntimeError(f"Missing or inconsistent {engine} skill")
        package = home / "独立 扩展.voiceaddon"
        shutil.copyfile(addon, package)
        author = control("guide", "--tts", "kokoro-http")["tts_plugin"]
        plugin = control("tts-plugin", "build", target / author["example"], "--out", home / "tts wheel")
        control(*plugin["install"])
        if control(*plugin["tts_skill"])["protocol"]["direction_mode"] != "none":
            raise RuntimeError("Generated plain TTS wheel advertised unsupported controls")
        control(*plugin["remove"])
        control("plugins", "install", package, "--offline")
        if "extension.companion" not in control("list")["groups"]:
            raise RuntimeError("Official extension was not registered")
        blank = dict(enabled=False, afterimage=False, computer_binding="",
                     afterimage_program="", afterimage_home="")
        if control("get", "extension.companion", *blank)["values"] != blank:
            raise RuntimeError("Companion defaults include an active integration or binding")
        if not control("schema", "extension.companion")["fields"].get("timezone"):
            raise RuntimeError("Companion settings not discoverable")
        data = control("extension", "companion", "init")["result"]
        if not Path(data["books"]).resolve().is_relative_to(home.resolve()) or data["mapped"]:
            raise RuntimeError("The optional workspace was not initialized in isolation")
        package.write_bytes(b"truncated download")
        rejected = control("plugins", "install", package, reject=True)
        if "SHA-256" not in rejected["error"] or "extension.companion" not in control("list")["groups"]:
            raise RuntimeError("Corrupt companion update affected the installed plugin")
        run_python(target, home, "-c", (
            "import pypdfium2, PIL, tzdata, voice_companion.runtime, subprocess; "
            "from voice_companion.solitude_browser import installation; "
            "node, package = installation(); "
            "assert (package.parents[1] / 'licenses/playwright-LICENSE').is_file(); "
            "subprocess.run([node, '-e', \"require('playwright-core').chromium.executablePath()\"], "
            "cwd=package.parent, check=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)"
        ))
        control("plugins", "rollback")
        if "extension.companion" in control("list")["groups"]:
            raise RuntimeError("Companion is still active after rollback")
        control("plugins", "rollback")
        control("plugins", "install", "ming-tiny")
        if not control("schema", "tts.ming-tiny")["fields"].get("model"):
            raise RuntimeError("Ming settings not discoverable")
        skill = control("tts-skill", "ming-tiny")
        if ("[Laughter]" not in skill.get("skill", "")
                or not control("tts-skill", "ming-tiny", "--known", skill["revision"]).get("unchanged")
                or control("get", "engines", "tts")["values"]["tts"] != ""):
            raise RuntimeError("Ming skill or default engine mismatch")
        control("plugins", "remove", "voice-ming-tiny")
        if "tts.ming-tiny" in control("list")["groups"]:
            raise RuntimeError("Ming still active after removal")
        control("plugins", "rollback")
        if not {"extension.companion", "tts.ming-tiny"}.issubset(control("list")["groups"]):
            raise RuntimeError("Optional plugin rollback failed")
        control("plugins", "remove", "voice-ming-tiny")
        control("plugins", "remove", "voice-companion")
        if {"extension.companion", "tts.ming-tiny"}.intersection(control("list")["groups"]):
            raise RuntimeError("Optional plugin is still active after removal")
    finally:
        marker.unlink()


def verify_release(archive, work, expected, addon):
    print("Checking unpacked content, launchers, isolated workers and plugin lifecycle", flush=True)
    home = work / "clean"
    home.mkdir()
    dest = home / "带空格的路径 Voice"
    with ZipFile(archive) as files:
        expected_members = {"Voice/" + name for name in [*expected, "SHA256SUMS"]}
        if set(files.namelist()) != expected_members or len(files.namelist()) != len(expected_members):
            raise ValueError("Unexpected archive contents")
        files.extractall(dest)
    target = dest / "Voice"
    for name, digest in expected.items():
        if sha(target / name) != digest:
            raise ValueError(f"Archive content mismatch: {name}")
    for launcher, module in GUI_LAUNCHERS.items():
        result = subprocess.run([target / f"{launcher}.exe", "--check"], cwd=home, timeout=90,
                                env=plugins.build_env(home, target / "runtime"))
        if result.returncode:
            # With no Windows console attached the launcher cannot print diagnostics.
            run_python(target, home, "-m", "package_check", module)
            raise RuntimeError(f"{launcher}.exe returned {result.returncode}")
    check_controller(target, home, addon)
    smoke_plugin(target, home)


def validate_lock(dependencies, *, packages=None):
    try:
        from packaging.requirements import Requirement
    except ImportError:
        # A clean build machine only needs the pip included with CPython.
        from pip._vendor.packaging.requirements import Requirement

    locked = {plugins.canonical(file.split("-")[0]): file.split("-")[1] for file in (lock.WHEELS if packages is None else packages)}
    target = dict(os_name="nt", sys_platform="win32", python_version=".".join(PY_VERSION.split(".")[:2]),
                  python_full_version=PY_VERSION, platform_machine="AMD64", platform_system="Windows")
    for dependency in dependencies:
        requirement = Requirement(dependency)
        if requirement.marker and not requirement.marker.evaluate(target):
            continue
        version = locked.get(plugins.canonical(requirement.name))
        if not version or version not in requirement.specifier:
            raise RuntimeError(f"Package lock mismatch: {dependency} (locked: {version})")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, default=Path(tempfile.gettempdir()) / "Voice-Windows-x64-cache")
    parser.add_argument("--output", type=Path, default=PROJECT / "dist")
    parser.add_argument("--offline", action="store_true", help="Require a populated download and npm cache")
    args = parser.parse_args()
    if sys.platform != "win32" or sys.maxsize <= 2**32:
        parser.error("Run this command with 64-bit Python on Windows x64.")
    project = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    validate_lock(project["dependencies"])
    extra = tomllib.loads((PROJECT / "extensions/companion/pyproject.toml").read_text(encoding="utf-8"))["project"]
    validate_lock(extra["dependencies"], packages=lock.EXTENSION_WHEELS)
    ming = tomllib.loads((PROJECT / "extensions/ming_tiny/pyproject.toml").read_text(encoding="utf-8"))["project"]
    validate_lock(ming["dependencies"])
    cache, output = args.cache.resolve(), args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="voice-dist-") as folder:
        work = Path(folder)
        target = work / "Voice"
        addon = stage(target, cache, work, args.offline, project["version"])
        expected = inventory(target, work)
        release = work / f"Voice-{project['version']}-windows-x64.zip"
        sources = work / "Voice-Qt-sources.zip"
        print("Writing archives", flush=True)
        zip_files(release, "Voice", {name: target / name for name in [*expected, "SHA256SUMS"]})
        zip_files(sources, "Voice-Qt-sources", {
            name: cache / "sources" / name for name in lock.QT_SOURCES
        }, compress=False)
        verify_release(release, work, expected, addon)
        publish_local(sources, output)
        publish_local(addon, output)
        publish_local(release, output)


if __name__ == "__main__":
    main()
