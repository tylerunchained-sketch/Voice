"""Reuse FLA warmup choices on Triton 3.3, before native cache_results support."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

_MAX_BYTES = 256 * 1024


def _read(path):
    try:
        with path.open("rb") as stream:
            data = stream.read(_MAX_BYTES + 1)
            return data if len(data) <= _MAX_BYTES else b""
    except OSError:
        return b""


def _write(path, data):
    if len(data) > _MAX_BYTES:
        raise ValueError("Too many tuning entries")
    if _read(path) == data:
        return
    temp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with temp:
            temp.write(data)
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _key_allowed(key):
    return all(type(v) in (int, bool) or (isinstance(v, str) and v.startswith("torch.")) for v in key)


def _signature(tuner):
    # Use the JIT's own dependency key and the complete ordered candidate set.
    # Never deserialize a Config or import anything named by a cache file.
    return _digest([tuner.fn.cache_key, tuner.keys, [c.all_kwargs() for c in tuner.configs]])


def _tuners():
    from triton.runtime.autotuner import Autotuner, Heuristics

    for name, module in tuple(sys.modules.items()):
        if module is None or not name.startswith("fla."):
            continue
        for attr, obj in tuple(vars(module).items()):
            if type(obj) is Heuristics:
                obj = obj.fn
            if (type(obj) is Autotuner and obj.base_fn.__module__ == name and len(obj.configs) > 1
                    and not obj.early_config_prune and not obj.perf_model
                    and not obj.user_defined_pre_hook and not obj.user_defined_post_hook
                    and not any(c.pre_hook for c in obj.configs)):
                yield name + "." + attr, obj


def _restore(tuners, records):
    restored = 0
    for name, tuner in tuners:
        if name not in records:
            continue
        signature, choices = records[name]
        if signature != _signature(tuner):
            continue
        for key, index in choices:
            if (type(index) is int and 0 <= index < len(tuner.configs)
                    and isinstance(key, list) and _key_allowed(key)):
                tuner.cache.setdefault(tuple(key), tuner.configs[index])
                restored += 1
    return restored


def warmup_choices(torch, device, *, save=False):
    """Advisory cache. Any unsupported runtime, file or key uses normal tuning."""
    directory = os.getenv("TRITON_CACHE_DIR")
    fla, triton = sys.modules.get("fla"), sys.modules.get("triton")
    if (not directory or os.getenv("FLA_CACHE_RESULTS", "1") != "1"
            or getattr(triton, "__version__", "") != "3.3.1" or not fla
            or getattr(sys.modules.get("fla.utils"), "SUPPORTS_AUTOTUNE_CACHE", False)):
        return 0
    try:
        from triton.compiler.compiler import triton_key

        gpu = torch.cuda.get_device_properties(device)
        identity = _digest([triton_key(), fla.__version__, torch.__version__, torch.version.cuda,
                            gpu.name, gpu.major, gpu.minor, gpu.multi_processor_count])
        path = Path(directory) / f"ming-fla-{identity[:20]}.json"
        if not save:
            data = _read(path)
            if not data:
                return 0
            checksum, records = json.loads(data)
            if not isinstance(records, dict) or checksum != _digest(records):
                return 0
            return _restore(_tuners(), records)

        records = {}
        for name, tuner in _tuners():
            choices = [(key, tuner.configs.index(config)) for key, config in tuner.cache.items()
                       if _key_allowed(key)]
            if choices:
                records[name] = (_signature(tuner), choices)
        if records:
            _write(path, json.dumps([_digest(records), records]).encode())
        return sum(len(choices) for _, choices in records.values())
    except Exception:
        # A cache miss must never invalidate an otherwise usable model.
        return 0
