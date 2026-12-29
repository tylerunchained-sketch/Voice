"""No network, installed plugins, desktop integration or user configuration required."""
from contextlib import chdir, nullcontext
import json
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile, ZipInfo

from tools import package, package_lock
from tools import package_plugins as manager
from voice import addons


def distribution(site, name, version, entry=None, group="agent"):
    metadata = site / f"{name.replace('-', '_')}-{version}.dist-info"
    metadata.mkdir(parents=True)
    (metadata / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n", encoding="utf-8")
    if entry:
        (metadata / "entry_points.txt").write_text(
            f"[voice.v1.{group}]\n{entry} = do_not_import:factory\n", encoding="utf-8")


def companion_file(root, extra=None):
    source = root / "另存为 陪伴.voiceaddon"
    with ZipFile(source, "w") as archive:
        for name in ("wheels/voice_companion-0.3.0-py3-none-any.whl", "browser/package.json",
                     "browser/node_modules/playwright-core/package.json", "licenses/playwright-LICENSE",
                     "THIRD_PARTY.json", "LICENSE"):
            archive.writestr("Voice-Companion/" + name, name)
        if extra:
            member = ZipInfo()
            member.filename = extra  # Bypass Windows writer normalization for the malformed fixture.
            archive.writestr(member, "invalid")
    catalog = root / "addons/catalog.json"
    catalog.parent.mkdir(exist_ok=True)
    catalog.write_text(json.dumps({"companion": {"version": "0.3.0", "sha256": package.sha(source)}}),
                       encoding="utf-8")
    return source


class PackagingTests(unittest.TestCase):
    def test_standalone_asset_name_and_digest_match_the_offline_catalog(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = companion_file(root)
        registry = manager.Registry(root)
        with patch.object(addons, "_portable", return_value=(registry, {})), \
                patch.object(registry, "show", return_value=[]):
            info = addons.plugin_status()
        self.assertEqual(info["bundled"], [])
        entry = info["standalone"]["companion"]
        self.assertEqual(entry["sha256"], package.sha(source))
        self.assertEqual(entry["install"], f'plugins install "{entry["filename"]}" --offline')
        archive = source.rename(root / "Voice-Companion-0.3.0-windows-x64.voiceaddon")
        with patch("builtins.print"):
            package.publish_local(archive, root)
        output = root / entry["filename"]
        self.assertEqual(package.sha(output), entry["sha256"])
        self.assertEqual(output.with_suffix(".voiceaddon.sha256").read_text(encoding="ascii"),
                         f'{entry["sha256"]}  {output.name}\n')

    def test_agent_links_work_in_both_the_manual_and_the_portable_root(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        package.stage_application(root)
        roadmap = (root / "docs/roadmap.md").read_text(encoding="utf-8")
        self.assertIn("](../addons/ming-tiny/README.md#streaming-latency)", roadmap)
        self.assertNotIn("](../extensions/ming_tiny/README.md", roadmap)
        for base, file in ((root, "AGENTS.md"), (root / "docs", "agent-quickstart.md")):
            text = (base / file).read_text(encoding="utf-8")
            for name in ("tts-plugin.md", "settings.md#表达规则tts-skill"):
                link = ("docs/" if base == root else "") + name
                self.assertIn("](" + link + ")", text)
                self.assertTrue((base / link.partition("#")[0]).is_file())

    def test_standalone_archive_rejects_unsafe_names_even_if_catalog_matches(self):
        for name in ("../outside", "Voice-Companion/../outside", "Voice-Companion/C:/x",
                     "Voice-Companion/browser\\outside", "Voice-Companion/browser/NUL.txt",
                     "Voice-Companion/browser/file:stream", "Voice-Companion//empty"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                source = companion_file(root, name)
                with self.assertRaisesRegex(ValueError, "路径"):
                    manager.unpack_companion(source, root / "staged", manager.Registry(root).standalone()["companion"])
                self.assertFalse((root / "outside").exists())

    def test_release_manifest_covers_every_production_module_and_bridge(self):
        source = package.PROJECT / "voice"
        self.assertSetEqual(set(package_lock.APPLICATION), {p.stem for p in source.glob("*.py")})
        self.assertSetEqual(set(package_lock.ENGINE_CONFIGS), {p.name for p in source.glob("*.conf")})
        self.assertSetEqual(set(package_lock.BRIDGE),
                            {p.name for p in (source / "bridge").glob("*.cjs")} | {"package.json", "package-lock.json"})
        self.assertSetEqual(
            set(package_lock.SKILLS),
            {p.relative_to(source / "skills").as_posix() for p in (source / "skills").rglob("*.md")},
        )
        for doc in package_lock.DOCUMENTATION:
            self.assertTrue((package.PROJECT / "docs" / doc).is_file(), doc)
        self.assertIn("tts-skills/ming-tiny-SKILL.md", package_lock.DOCUMENTATION)
        guide = (package.PROJECT / "docs/tts-skills/ming-tiny-SKILL.md").read_text(encoding="utf-8")
        native = package.PROJECT / "extensions/ming_tiny/voice_ming_tiny/SKILL.md"
        self.assertEqual(guide.split("\n---\n", 1)[0].strip(), native.read_text(encoding="utf-8").strip())
        for slug, files in (("companion", package_lock.COMPANION_FILES), ("ming_tiny", package_lock.MING_TINY_FILES)):
            folder = package.PROJECT / "extensions" / slug / ("voice_" + slug)
            self.assertSetEqual(set(files), {p.relative_to(folder).as_posix() for p in folder.rglob("*")
                                              if p.suffix in (".py", ".mjs") or p.name == "SKILL.md"})

    def test_optional_bundles_are_unambiguous_offline_and_never_fall_through_to_the_index(self):
        from argparse import Namespace
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            registry = Mock()
            registry.show.return_value = []
            for name in ("companion", "ming-tiny"):
                with self.subTest(name=name):
                    args = Namespace(operation="install", source=name, index=False, offline=False)
                    self.assertIsNone(addons.bundle(root, name))
                    with self.assertRaises(ValueError):
                        addons.change_registry(registry, args, {})
                    registry.change.assert_not_called()
                    dest = root / "addons" / name
                    dest.mkdir(parents=True)
                    prefix = "voice_" + name.replace("-", "_")
                    wheel = dest / f"{prefix}-1.0-py3-none-any.whl"
                    wheel.touch()
                    self.assertEqual(addons.bundle(root, name), wheel)
                    addons.change_registry(registry, args, {name: wheel})
                    registry.change.assert_called_once_with("install", str(wheel), offline=True)
                    registry.reset_mock()
                    (dest / f"{prefix}-2.0-py3-none-any.whl").touch()
                    self.assertIsNone(addons.bundle(root, name))
                    args.index = True
                    addons.change_registry(registry, args, {name: wheel})
                    registry.change.assert_called_once_with("install", name, offline=False, index=True)
                    registry.reset_mock()
            self.assertIsNone(addons.bundle(root, "../untrusted"))

    def test_lock_checks_the_actual_distribution_versions(self):
        deps = tomllib.loads((package.PROJECT / "pyproject.toml").read_text(encoding="utf-8"))
        package.validate_lock(deps["project"]["dependencies"])
        ming = package.PROJECT / "extensions/ming_tiny/pyproject.toml"
        package.validate_lock(tomllib.loads(ming.read_text(encoding="utf-8"))["project"]["dependencies"])
        for spec in ("numpy>=9999", "example-not-locked", "pywin32==1; sys_platform == 'win32'",
                     "pywin32==2; os_name == 'nt'"):
            with self.subTest(spec=spec), self.assertRaisesRegex(RuntimeError, "lock mismatch"):
                package.validate_lock([spec])

    def test_only_reviewed_inputs_are_accepted(self):
        for group in (package_lock.WHEELS, package_lock.BUILD_WHEELS):
            for name, digest in group.items():
                self.assertTrue(name.endswith(".whl"))
                self.assertRegex(digest, "^[0-9a-f]{64}$")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "wheel.whl"
            with self.assertRaises(FileNotFoundError):
                package.fetch(path, None, "0" * 64, True)
            path.write_bytes(b"corrupt cache")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                package.fetch(path, None, "0" * 64, True)
            self.assertEqual(package.fetch(path, None, package.sha(path), True), path)

    def test_failed_wheel_copy_does_not_publish_an_incomplete_cache_file(self):
        import hashlib

        name = "probe-1.0-py3-none-any.whl"
        data = b"synthetic cache input"
        wheels = {name: hashlib.sha256(data).hexdigest()}

        def download(command, **kwargs):
            (Path(kwargs["cwd"]) / name).write_bytes(data)

        def interrupt(source, target):
            Path(target).write_bytes(data[:5])
            raise OSError("interrupted")

        with tempfile.TemporaryDirectory() as folder, patch.object(subprocess, "run", side_effect=download), \
                patch.multiple(package_lock, WHEELS=wheels, BUILD_WHEELS={}):
            work = Path(folder)
            target = work / "wheels" / name
            with patch.object(package.shutil, "copyfile", side_effect=interrupt), self.assertRaises(OSError):
                package.fetch_wheels(work, work, False)
            self.assertFalse(target.exists())
            self.assertEqual(list(target.parent.iterdir()), [])
            package.fetch_wheels(work, work, False)
            self.assertEqual(target.read_bytes(), data)

    def test_data_and_build_path_checks(self):
        for name in ("../outside", "C:/machine/a", "/absolute", r"bad\path", "voice/.env.local",
                     "voice/settings.ini", "profiles/clip.wav", "app/x.onnx", "config.json",
                     "libs/__pycache__/x.pyc", "a.sqlite", "voice/key.pem", "libs/direct_url.json",
                     "logs/dictation-demo.log", "logs/dictation-demo.log.1", "voice/Ming.LOG.old", "Voice.profile"):
            with self.subTest(file=name), self.assertRaises(ValueError):
                package.audit_member(name, b"", [])
        package.audit_member("runtime/Lib/site-packages/certifi/cacert.pem", b"", [])
        with self.assertRaises(ValueError):
            package.audit_member("voice/example.py", b"test-private-path", [b"private-path"])
        with self.assertRaises(ValueError):
            package.audit_member("voice/synthetic.pyd", "Example-PATH".encode("utf-16-le"),
                                 ["example-path".encode("utf-16-le")])

    def test_wheel_runtime_and_license_selection(self):
        for name in ("PySide6/QtCore.pyd", "PySide6/Qt6Widgets.dll", "PySide6/plugins/platforms/qwindows.dll",
                     "PySide6/plugins/platforms/qoffscreen.dll", "numpy-1.dist-info/licenses/LICENSE.txt",
                     "_sounddevice_data/portaudio-binaries/libportaudio64bit.dll", "scipy/signal/__init__.py",
                     "opencc/NOTICE.txt", "opencc/config/t2s.json", "pypinyin/phrases_dict.json"):
            self.assertTrue(package.keep_wheel_file(name), name)
        for name in ("PySide6/designer.exe", "test/original.wav", "pkg/tests/secret.npy", "host.pth",
                     "PySide6/Qt6Designer.dll", "_sounddevice_data/portaudio-binaries/libportaudio.dylib"):
            self.assertFalse(package.keep_wheel_file(name), name)

    def test_home_and_credentials_are_not_inherited(self):
        keys = {"VOICE_DISCORD_TOKEN", "OPENAI_API_KEY", "NPM_TOKEN", "PIP_INDEX_URL", "UV_INDEX_URL",
                "USERPROFILE", "PYTHONPATH", "PATH", "QT_PLUGIN_PATH"}
        with patch.dict(os.environ, {key: "caller-secret" for key in keys}):
            env = manager.build_env("new-home", "runtime")
        self.assertEqual(env["USERPROFILE"], "new-home")
        self.assertFalse(any("caller-secret" in value for value in env.values()))

    def test_manifest_round_trip_rejects_arbitrary_paths_and_startup_code(self):
        active = ["a" * 32, "b" * 32]
        for previous in (None, [], ["c" * 32]):
            content = manager.manifest(active, previous)
            self.assertEqual(manager.parse_manifest(content), (active, previous))
        for line in ("import site", "/tmp/custom", "../extensions/../bad", "# previous: ../bad"):
            with self.assertRaises(ValueError):
                manager.parse_manifest(manager.manifest() + line + "\n")


@unittest.skipUnless(sys.platform == "win32", "uses a Windows file lock")
class PortablePluginTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.registry = manager.Registry(Path(folder.name))
        self.registry.runtime.mkdir()
        self.registry.path.write_text(manager.manifest(), encoding="utf-8")
        self.registry.directory.mkdir()

    def install(self, revision, version="1.0", name="demo", entry="probe", dependency=None):
        key = revision * 32
        site = self.registry.directory / key
        distribution(site, name, version, entry)
        if dependency:
            distribution(site, "sample-dep", dependency)
        with patch.object(self.registry, "_stage", return_value=nullcontext((key, manager.describe(site)))):
            self.registry.change("install", name)

    def test_addon_is_always_offline_and_reader_files_follow_removal_and_rollback(self):
        root = self.registry.runtime.parent
        source = companion_file(root)

        def run(command, **kwargs):
            self.assertTrue({"--offline", "--no-index", "--no-build"}.issubset(command))
            self.assertEqual(Path(command[-1]).name, "voice_companion-0.3.0-py3-none-any.whl")
            self.assertEqual(Path(command[-1]).parent, command[command.index("--find-links") + 1])
            site = Path(command[command.index("--target") + 1])
            distribution(site, "voice-companion", "0.3.0", "companion", "extension")
            return subprocess.CompletedProcess(command, 0, stdout="")

        with patch.object(subprocess, "run", side_effect=run):
            self.registry.change("install", str(source))
        key, = self.registry.read()[0]
        installed = self.registry.directory / key
        self.assertTrue((installed / "browser/node_modules/playwright-core/package.json").is_file())
        self.assertTrue((installed / "licenses/playwright-LICENSE").is_file())
        self.assertTrue((installed / "THIRD_PARTY.json").is_file())
        self.assertFalse((root / "addons/companion").exists())
        self.registry.change("remove", "voice-companion")
        self.assertFalse(self.registry.show())
        self.registry.change("rollback")
        self.assertEqual(self.registry.read()[0], [key])
        self.assertTrue((installed / "browser/package.json").is_file())

    def test_unverified_addon_never_reaches_installer_or_changes_existing_plugins(self):
        self.install("a")
        before = self.registry.path.read_bytes()
        root = self.registry.runtime.parent
        source = companion_file(root)
        with patch.object(subprocess, "run") as run:
            with self.assertRaisesRegex(ValueError, "离线"):
                self.registry.change("install", str(source), index=True)
            source.write_bytes(b"incomplete download")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                self.registry.change("install", str(source))
            (root / "addons/catalog.json").unlink()
            with self.assertRaisesRegex(ValueError, "清单"):
                self.registry.change("install", str(source))
            with self.assertRaisesRegex(ValueError, "找不到"):
                self.registry.change("install", "file-that-does-not-exist.voiceaddon")
            run.assert_not_called()
        self.assertEqual(self.registry.path.read_bytes(), before)

    def test_wrong_entry_in_a_staged_addon_cannot_replace_the_active_plugin(self):
        self.install("a")
        before = self.registry.path.read_bytes()
        source = companion_file(self.registry.runtime.parent)

        def run(command, **kwargs):
            site = Path(command[command.index("--target") + 1])
            distribution(site, "voice-companion", "0.3.0", "different", "extension")
            return subprocess.CompletedProcess(command, 0, stdout="")

        with patch.object(subprocess, "run", side_effect=run), self.assertRaisesRegex(ValueError, "入口"):
            self.registry.change("install", str(source), offline=True)
        self.assertEqual(self.registry.path.read_bytes(), before)

    def test_upgrades_removal_rollback_and_preserving_files(self):
        self.install("a", name="demo-plugin")
        self.install("b", version="2.0", name="Demo_Plugin")
        self.assertEqual(self.registry.show(), [("Demo_Plugin", "2.0", ["agent/probe"])])
        self.registry.change("rollback")
        self.assertEqual(self.registry.show()[0][1], "1.0")
        self.registry.change("remove", "demo.plugin")
        self.assertEqual(self.registry.show(), [])
        self.assertTrue((self.registry.directory / ("a" * 32)).is_dir())
        self.registry.change("rollback")
        self.assertEqual(self.registry.show()[0][1], "1.0")

    def test_failed_update_or_collision_preserves_working_configuration(self):
        self.install("a", dependency="1.0")
        old = self.registry.path.read_bytes()
        with self.assertRaises(ValueError):
            self.install("b", name="other")
        with self.assertRaises(ValueError):
            self.install("c", name="third", entry="cli")
        with self.assertRaises(ValueError):
            self.install("d", name="fourth", entry="other", dependency="2.0")
        with self.assertRaises(ValueError):
            self.registry.change("remove", "missing")
        self.assertEqual(self.registry.path.read_bytes(), old)
        self.assertEqual(self.registry.show()[0][1], "1.0")

    def test_installer_uses_a_clean_process_and_reuses_runtime_dependencies(self):
        base = self.registry.runtime / "Lib/site-packages"
        distribution(base, "package-already-bundled", "1.0")
        wheel = self.registry.runtime.parent / "example.whl"
        wheel.touch()

        def run(command, **kwargs):
            target = Path(command[command.index("--target") + 1])
            self.assertEqual(len(list(target.glob("*.dist-info"))), 1)
            self.assertIn("--offline", command)
            self.assertIn("--no-config", command)
            self.assertIn("--no-python-downloads", command)
            self.assertNotIn("VOICE_DISCORD_TOKEN", kwargs["env"])
            self.assertEqual(command[-1], str(wheel.resolve()))
            distribution(target, "sample", "1.0", "sample")
            return subprocess.CompletedProcess(command, returncode=0, stdout="")

        with patch.dict(os.environ, {"VOICE_DISCORD_TOKEN": "fake"}), patch.object(subprocess, "run", run):
            self.registry.change("install", str(wheel), offline=True)
        self.assertEqual(self.registry.show(), [("sample", "1.0", ["agent/sample"])])
        active = self.registry.directory / self.registry.read()[0][0]
        self.assertEqual(len(list(active.glob("*.dist-info"))), 1)

    def test_failed_subprocess_and_invalid_input_leave_active_list_untouched(self):
        self.install("a")
        original = self.registry.path.read_bytes()
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "failed")):
            with self.assertRaisesRegex(RuntimeError, "failed"):
                self.registry.change("install", "demo")
        with self.assertRaises(ValueError):
            self.registry.change("install", "--target")
        self.assertEqual(self.registry.path.read_bytes(), original)


    def test_pypi_name_matching_local_folder_is_not_installed_from_local_directory(self):
        self.enterContext(chdir(package.PROJECT))
        self.assertTrue(Path("docs").is_dir())

        def run(command, **kwargs):
            self.assertEqual(command[-1], "docs")
            target = Path(command[command.index("--target") + 1])
            distribution(target, "docs", "1", "example")
            return subprocess.CompletedProcess(command, 0, stdout="")

        with patch.object(subprocess, "run", side_effect=run):
            self.registry.change("install", "docs", index=True)
        self.assertEqual(self.registry.show(), [("docs", "1", ["agent/example"])])
        with self.assertRaises(ValueError):
            self.registry.change("install", "./docs", index=True)

    def test_colliding_plugin_never_leaves_an_orphan_install(self):
        self.install("a")

        def run(command, **kwargs):
            target = Path(command[command.index("--target") + 1])
            distribution(target, "other", "1", "probe")
            return subprocess.CompletedProcess(command, 0, stdout="")

        before = set(self.registry.directory.iterdir())
        with patch.object(subprocess, "run", side_effect=run), self.assertRaises(ValueError):
            self.registry.change("install", "other", index=True)
        self.assertEqual(set(self.registry.directory.iterdir()), before)

    def test_transient_replace_contention_retries_and_permanent_failure_cleans_up(self):
        self.install("a")
        saved = self.registry.path.read_bytes()
        replace = Path.replace
        attempts = []

        def blocked(path, target):
            attempts.append(path)
            if len(attempts) < 3:
                raise PermissionError("in use")
            return replace(path, target)

        with patch.object(Path, "replace", side_effect=PermissionError("in use")), \
                patch.object(manager.time, "sleep"), self.assertRaises(PermissionError):
            self.registry.change("remove", "demo")
        self.assertEqual(self.registry.path.read_bytes(), saved)
        self.assertEqual(list(self.registry.runtime.iterdir()), [self.registry.path])
        with patch.object(Path, "replace", new=blocked), patch.object(manager.time, "sleep"):
            self.registry.change("remove", "demo")
        self.assertEqual(len(attempts), 3)
        self.assertEqual(self.registry.show(), [])
        self.registry.change("rollback")
        self.assertEqual(self.registry.show()[0][0], "demo")


    def test_failed_manifest_swap_cleans_only_the_new_extension_and_preserves_rollback(self):
        self.install("a")
        self.install("b", version="2")
        before = set(self.registry.directory.iterdir())
        saved = self.registry.path.read_bytes()

        def run(command, **kwargs):
            site = Path(command[command.index("--target") + 1])
            distribution(site, "demo", "3", "probe")
            return subprocess.CompletedProcess(command, 0, stdout="")

        with patch.object(subprocess, "run", side_effect=run), patch.object(Path, "replace",
                side_effect=PermissionError("busy")), patch.object(manager.time, "sleep"), \
                self.assertRaises(PermissionError):
            self.registry.change("install", "demo", index=True)
        self.assertEqual(set(self.registry.directory.iterdir()), before)
        self.assertEqual(saved, self.registry.path.read_bytes())
        self.assertEqual(self.registry.show()[0][1], "2")
        self.registry.change("rollback")
        self.assertEqual(self.registry.show()[0][1], "1.0")

    def test_index_declines_wrong_distribution_and_cli_rejects_switch_as_a_name(self):
        from io import StringIO

        def run(command, **kwargs):
            site = Path(command[command.index("--target") + 1])
            distribution(site, "other", "3", "probe")
            return subprocess.CompletedProcess(command, 0, stdout="")

        with patch.object(subprocess, "run", side_effect=run), self.assertRaisesRegex(ValueError, "包名"):
            self.registry.change("install", "demo", index=True)
        with patch.object(manager, "Registry", return_value=self.registry), \
                patch.object(sys, "argv", ["manager", "install", "--index", "--", "--help"]), \
                patch.object(sys, "stderr", StringIO()), patch.object(subprocess, "run") as called:
            self.assertEqual(manager.main(), 1)
            called.assert_not_called()
        self.assertEqual(self.registry.show(), [])
