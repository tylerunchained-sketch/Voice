"""One settings writer per profile. Changes are compared and committed as one INI update."""
import hashlib
import json
from pathlib import Path
import re
import time
import uuid

from PySide6.QtCore import QLockFile, QSettings

from . import plugins
from .configuration import PROVIDERS, SWITCHES, plan, schema, validate, validate_group
from .preferences import CLI_FIELDS, option_key


def lock_for(settings):
    path = Path(settings.fileName())
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(path) + ".writer")
    lock.setStaleLockTime(0)
    return lock


def reopen(settings):
    fresh = QSettings(settings.fileName(), QSettings.Format.IniFormat)
    fresh.setFallbacksEnabled(False)
    return fresh


def sync(settings):
    settings.sync()
    if settings.status() != QSettings.Status.NoError:
        raise OSError("无法同步 Voice 配置，请检查文件和目录权限。")


def revision(settings):
    sync(settings)
    path = Path(settings.fileName())
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        data = b""
    return hashlib.sha256(data).hexdigest()


def backup_directory(settings):
    return Path(settings.fileName() + ".backups")


def _normal(value):
    if value is None:
        return None
    if type(value) is bool:
        return str(value).lower()
    return str(value)


def _backup(settings, before, after):
    directory = backup_directory(settings)
    directory.mkdir(exist_ok=True)
    name = f"{time.time_ns()}-{uuid.uuid4().hex}"
    file = directory / (name + ".json")
    data = json.dumps(dict(before=before, after=after), ensure_ascii=False).encode("utf8")
    with file.open("xb") as stream:
        stream.write(data)
    if file.read_bytes() != data:
        raise OSError("未能核对本机备份，设置尚未改动。")
    return name


def _changed():
    raise ValueError("这些设置在上次操作之后已更改，请重新读取，避免覆盖后续修改。")


def _undo_fields(before, after, current, *, nested=False):
    """Undo only our own fields. Do not discard another edit in the same dialog."""
    missing = object()
    result = dict(current)
    for key in before.keys() | after.keys():
        original = before.get(key, missing)
        changed = after.get(key, missing)
        now = current.get(key, missing)
        if original == changed:
            continue
        if now != changed:
            if not (nested and isinstance(changed, dict) and isinstance(now, dict)
                    and (original is missing or isinstance(original, dict))):
                _changed()
            result[key] = _undo_fields({} if original is missing else original, changed, now)
        elif original is missing:
            result.pop(key)
        else:
            result[key] = original
    return result


def _restore_value(key, before, after, current):
    if _normal(current) == _normal(after):
        return before
    if not (key.startswith("options/") or key in ("cli/presets", "audio", "dictation", "t3/projects")):
        _changed()
    old = json.loads(before) if before is not None else {}
    edited = json.loads(after) if after is not None else {}
    live = json.loads(current) if current is not None else {}
    if not all(isinstance(item, dict) for item in (old, edited, live)):
        _changed()
    if key == "options/agent/cli" and len({row.get("provider") or "codex" for row in (old, edited, live)}) > 1:
        _changed()
    restored = _undo_fields(old, edited, live, nested=key == "cli/presets")
    return json.dumps(restored, ensure_ascii=False) if restored or before is not None else None


def _object(value):
    data = {} if value is None else json.loads(value)
    if not isinstance(data, dict):
        raise ValueError("预期为一组设置。")
    return data


def _reconcile_cli(settings, proposed):
    """The active launcher is also one of the provider presets. Restore both views."""
    key, profiles = option_key("agent", "cli"), "cli/presets"
    if key not in proposed and profiles not in proposed:
        return
    selected = _object(proposed.get(key, settings.value(key)))
    provider = selected.get("provider") or "codex"
    restored = _object(proposed.get(profiles, settings.value(profiles)))
    # A switch back may reveal launcher edits made while that provider was
    # inactive. Conversely, undoing an inactive preset after selecting it
    # must also change the live copy, or the next save will resurrect it.
    if provider in restored or (key not in proposed and provider in _object(settings.value(profiles))):
        merged = {k: v for k, v in selected.items() if k not in CLI_FIELDS}
        merged.update(restored.get(provider, {}))
        if merged != selected:
            proposed[key] = json.dumps(merged, ensure_ascii=False) if merged else None


def _validate_options(group, options):
    specs = schema(group)
    for key, value in options.items():
        if key in specs:
            validate(specs[key], value)
    validate_group(group, options)


def _validate_saved(key, value):
    if value is None:
        return
    if key in SWITCHES:
        if type(value) is bool or isinstance(value, str) and value in ("true", "false"):
            return
    elif key in ("speed", "volume"):
        if type(value) is int or isinstance(value, str) and re.fullmatch(r"[0-9]{1,3}", value):
            validate(schema("desktop")[key], int(value) / 100 if key == "speed" else int(value))
            return
    elif isinstance(value, str) and "\x00" not in value:
        if key == "snippets":
            validate(schema("reading")["snippets"], json.loads(value))
        elif key == "t3/projects":
            validate(schema("t3")["projects"], json.loads(value))
        elif key == "t3/reply_mode":
            validate(schema("t3")["reply_mode"], value)
        elif key in ("audio", "dictation"):
            _validate_options(key, _object(value))
        elif key == "cli/presets":
            for name, options in _object(value).items():
                if name not in PROVIDERS or not isinstance(options, dict) or set(options).difference(CLI_FIELDS):
                    raise ValueError("命令行预设格式不正确。")
                _validate_options("cli." + name, options)
        elif key.startswith("options/"):
            _, kind, name = key.split("/")
            options = _object(value)
            # Do not import third-party plugin factories or query audio devices here.
            if name in plugins.BUILTINS.get(kind, {}) and (kind, name) != ("tts", "windows"):
                _validate_options(kind + "." + name, options)
        return
    raise ValueError("备份中的设置类型不正确。")


def _read_backup(settings, name):
    if not isinstance(name, str) or not re.fullmatch(r"[0-9]+-[a-f0-9]{32}", name):
        raise ValueError("请提供上次修改返回的 undo_id。")
    data = json.loads((backup_directory(settings) / (name + ".json")).read_bytes())
    allowed = set(SWITCHES) | {"agent", "channel", "tts", "asr", "volume", "speed", "t3/launcher",
                               "t3/projects", "t3/reply_mode", "audio", "dictation", "cli/presets", "snippets"}
    before, after = data["before"], data["after"]
    if (not isinstance(before, dict) or not isinstance(after, dict) or before.keys() != after.keys()
            or any(key not in allowed and not re.fullmatch(r"options/(?:tts|asr|agent|channel|channel_access|extension)/[^/\\]+", key)
                   for key in before)
            or any(value is not None and type(value) not in (bool, str, int)
                   for entry in (before, after) for value in entry.values())):
        raise ValueError("备份格式不正确。")
    for entry in (before, after):
        for key, value in entry.items():
            _validate_saved(key, value)
    proposed = {key: _restore_value(key, before[key], value, settings.value(key)) for key, value in after.items()}
    _reconcile_cli(settings, proposed)
    for key, value in proposed.items():
        _validate_saved(key, value)
    return proposed


def _save(settings, items):
    for key, value in items.items():
        if value is None:
            settings.remove(key)
        else:
            settings.setValue(key, value)
    sync(settings)


def write_fields(settings, changes, *, before=None):
    """Write one GUI edit or CLI patch. The caller already holds the profile writer lock."""
    if before is None:
        before = {key: settings.value(key) for key in changes}
    # An empty key alone can come from a fresh profile. Remember only an
    # explicit switch from an available engine to off, in the same INI write.
    if changes.get("tts") == "" and before.get("tts") and before["tts"] in plugins.names("tts"):
        changes = {**changes, "ui/tts_used": True}
        before = {**before, "ui/tts_used": settings.value("ui/tts_used")}
    try:
        _save(settings, changes)
    except OSError:
        # QSettings instances for the same file share pending writes. Reopening
        # resets the error flag but cannot by itself discard a failed edit.
        try:
            _save(settings, before)
        except OSError:
            pass
        raise


def commit(settings, request, *, describe):
    """Runs under the profile's writer lock, on the panel thread if it is open."""
    version = revision(settings)
    if request["expected"] is not None and request["expected"] != version:
        raise ValueError("设置已经发生变化，请重新读取当前值。")
    if request["action"] == "undo":
        proposed = _read_backup(settings, request["undo_id"])
    elif request["action"] == "apply":
        proposed = plan(settings, request["patch"], describe)
    else:
        raise ValueError("未知设置操作。")
    changes = {k: v for k, v in proposed.items() if _normal(settings.value(k)) != _normal(v)}
    result = dict(revision=version, changed=sorted(changes), dry_run=bool(request.get("dry_run")))
    if result["dry_run"] or not changes:
        return result
    before = {k: settings.value(k) for k in changes}
    backup = _backup(settings, before, changes)
    if version != revision(settings):
        raise ValueError("保存前配置已更新，请重新读取当前值。")
    try:
        write_fields(settings, changes, before=before)
    except OSError as error:
        raise OSError(f"写入配置失败，请核对原设置。本地备份为 {backup}。") from error
    return dict(result, revision=revision(settings), undo_id=backup)
