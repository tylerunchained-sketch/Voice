"""Privacy-safe rotating diagnostic log for Right Alt dictation.

Never logs transcript content, raw exception text, worker stderr, window titles,
or credentials.
"""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import threading

from .plugins import BUILTINS
from .t3_integration import is_t3_process


MAX_BYTES = 256 * 1024

_ALLOWED_FIELDS = frozenset({
    "asr", "composer", "direct", "duration_s", "elapsed_ms", "error_code",
    "focus_fail", "has_editor", "has_partial", "has_url", "id", "incomplete",
    "is_latest", "kind", "limited", "partial_len", "paste", "pending", "reason",
    "retrying", "route_status", "route_via", "start_proc", "end_proc",
    "current_proc", "start_err", "end_err", "status", "text_len", "type_error",
})


class DictationLogger:
    """Append compact allowlisted JSONL diagnostic records beside the profile."""

    def __init__(self, settings_path: str | Path | None = None):
        self._lock = threading.Lock()
        self._closed = False
        self.path = self._resolve_path(settings_path)

    def close(self) -> None:
        with self._lock:
            self._closed = True

    @staticmethod
    def _resolve_path(settings_path: str | Path | None) -> Path | None:
        if not settings_path:
            return None
        target = Path(settings_path)
        if not str(target).strip():
            return None
        stem = target.stem or "voice"
        return target.parent / "logs" / f"dictation-{stem}.log"

    def record(self, event_name: str, /, **fields) -> None:
        if self.path is None or self._closed:
            return
        try:
            entry = {
                "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "event": str(event_name),
            }
            for key, value in fields.items():
                if key not in _ALLOWED_FIELDS or not isinstance(value, (str, int, float, bool)):
                    continue
                if key in {"start_proc", "end_proc", "current_proc"}:
                    value = ("t3" if is_t3_process(str(value)) else "other") if value else ""
                elif key == "asr" and value not in BUILTINS["asr"]:
                    value = "plugin"
                entry[key] = value
            line = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")
            with self._lock:
                if self._closed:
                    return
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if self.path.exists() and self.path.stat().st_size + len(line) > MAX_BYTES:
                    backup = self.path.with_suffix(self.path.suffix + ".1")
                    os.replace(self.path, backup)
                with self.path.open("ab") as handle:
                    handle.write(line)
        except Exception:
            pass
