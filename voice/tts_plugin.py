"""Build reviewed, single-engine TTS wheels without running build scripts or adapter code."""
import ast
import base64
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
from zipfile import ZipFile, ZipInfo

from .plugins import BUILTINS
from .tts_skill import protocol_from_dict, validate_protocol


DRAFT = {
    "format": 1, "engine": "", "version": "0.1.0", "source": "", "requirements": "",
    "protocol": {"direction_mode": "", "cues": None}, "sample_text": "你好。",
    "http": {"text": "", "audio": "", "options": [], "constants": {}},
}
DOC = "docs/tts-plugin.md"
EXAMPLE = "docs/tts-kokoro.json"
ENTRY = '''"""Voice v1 TTS plugin."""
import json
from pathlib import Path

from .adapter import Adapter


class Speaker(Adapter):
    def tts_protocol(self):
        return json.loads(Path(__file__).with_name("protocol.json").read_text(encoding="utf-8"))

    def tts_skill(self):
        return Path(__file__).with_name("SKILL.md")
'''


def guidance(spec="tts.json"):
    return dict(
        docs=DOC, example=EXAMPLE, format=1,
        init=["tts-plugin", "init", spec], check=["tts-plugin", "check", spec],
        build=["tts-plugin", "build", spec, "--out", "wheel"],
        missing=_missing(DRAFT, False),
        verify_official=[
            "核实官方文档、版本、模型和模式、许可、运行库及实际可用接口。只记录公开资料。",
            "核实请求字段、鉴权、必填项、默认值、音频封装、采样率和声道。勿按名称猜参数。",
            "逐项确认语气预设映射或自由指令限制、标签原文与位置。无能力填 none 和 []。",
        ],
        note="先找可信现成插件。没有时填写草稿。本机 HTTP JSON 之外的接口移除 http，"
             "改用 --adapter 指定自行编写并审过的 Python 文件。核对 wheel 后按构建结果安装、验证和撤销。"
             "不下载模型或执行文档中的脚本。导入 Skill 不能增加底层能力。",
    )


def add_commands(commands):
    cmd = commands.add_parser("tts-plugin", help="按已核实的接口说明离线生成 TTS 插件、协议和 Skill")
    actions = cmd.add_subparsers(dest="operation", required=True)
    for name, help_text in (("init", "创建待填写的 JSON"), ("check", "检查映射并预览表达规则"),
                            ("build", "生成可离线安装的 wheel")):
        action = actions.add_parser(name, help=help_text)
        action.add_argument("spec", type=Path)
        if name != "init":
            action.add_argument("--adapter", type=Path, help="用可信 Python Adapter 替代本机 HTTP 映射")
        if name == "build":
            action.add_argument("--out", type=Path, required=True, help="输出目录，不覆盖同名文件")


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n"


def _keys(data, allowed, section):
    if not isinstance(data, dict):
        raise ValueError(f"{section} 需要 JSON 对象")
    unknown = data.keys() - set(allowed)
    if unknown:
        raise ValueError(f"{section} 不支持字段 {sorted(unknown)}")


def _missing(spec, custom):
    required = ["engine", "version", "source", "requirements"]
    missing = [key for key in required if not isinstance(spec.get(key), str) or not spec[key].strip()]
    protocol = spec.get("protocol", {})
    _keys(protocol, ("direction_mode", "tone_presets", "max_direction_chars", "cues"), "protocol")
    mode = protocol.get("direction_mode")
    if not mode:
        missing.append("protocol.direction_mode")
    if protocol.get("cues") is None:
        missing.append("protocol.cues")
    if mode == "presets" and not protocol.get("tone_presets"):
        missing.append("protocol.tone_presets")
    if mode == "free" and not protocol.get("max_direction_chars"):
        missing.append("protocol.max_direction_chars")
    if not custom:
        mapping = spec.get("http", {})
        _keys(mapping, ("text", "direction", "neutral", "audio", "options", "constants"), "http")
        missing.extend("http." + key for key in ("text", "audio") if not mapping.get(key))
        if mode in ("presets", "free") and not mapping.get("direction"):
            missing.append("http.direction")
    return missing


def _expression(engine, data, text, free_example, usage):
    from .probe import _expression as parse_expression

    if (not isinstance(text, str) or not text.strip() or not text.isprintable() or len(text) > 160
            or "<" in text or ">" in text):
        raise ValueError("sample_text 请用不含标记的单行公开测试短句")
    if not isinstance(usage, str) or (usage and not usage.isprintable()):
        raise ValueError("usage 仅用于单行表达说明")
    protocol = validate_protocol(protocol_from_dict(data, engine=engine))
    mode = protocol.direction_mode
    if free_example is not None and mode != "free":
        raise ValueError("仅 free 模式可设 free_example")
    if ("tone_presets" in data) != (mode == "presets") or ("max_direction_chars" in data) != (mode == "free"):
        raise ValueError("仅 presets 填 tone_presets，仅 free 填 max_direction_chars")
    cues = protocol.cues
    if (list(cues) != data["cues"] or len(set(c.casefold() for c in cues)) != len(cues)
            or any(not c.isprintable() or "<!--" in c or "-->" in c or "  " in c for c in cues)):
        raise ValueError("cues 需为不重复、可直接写进单行注释的原生标签")
    prompt = [f"当前合成引擎 {engine}。默认自然说话。"]
    sample = ""
    if mode == "presets":
        for name, value in protocol.tone_presets:
            if (not re.fullmatch(r"[\w-]+", name) or not value.strip() or not value.isprintable()
                    or protocol.resolve_tone("tone: " + name) != (value, 1)):
                raise ValueError("预设名限字母、数字、中文、下划线和短横线，映射值须是非空原生指令")
        sample = f"<!-- tone: {protocol.tone_presets[0][0]} -->"
        prompt.append(f"语气变化时在句前写 {sample}，仅本句。可选 " + "、".join(protocol.preset_map()) + "。")
    elif mode == "free":
        instruction = free_example if free_example is not None else "轻柔"[:protocol.max_direction_chars]
        if (not isinstance(instruction, str) or not instruction.isprintable()
                or protocol.resolve_tone("tone: " + instruction) != (instruction, 1)):
            raise ValueError("free_example 必须为协议允许的自由指令")
        sample = f"<!-- tone: {instruction} -->"
        prompt.append(f"语气变化时在句前写 {sample}，仅本句。自由指令限 {protocol.max_direction_chars} 字，"
                      "不用换行、尖括号或竖线。")
    else:
        prompt.append("不写语气指令。")
    if cues:
        cue = f"<!-- cue: {cues[0]} -->"
        sample += cue
        prompt.append(f"在发声处写 {cue}，仅可用 " + "、".join(cues) + "。不要裸写标签。")
    else:
        prompt.append("不写副语言标签。")
    compact = "".join(prompt) + usage
    example = sample + text
    body = (f"# {engine} 语音表达\n\n{compact}\n\n示例\n\n~~~text\n{example}\n~~~\n\n"
            "只在确有表达需要时使用标记。保留能独立阅读的正文，不朗读控制指令。换引擎后重新查询规则。\n")
    result = dict(data, engine=engine, compact_prompt=compact, max_tone_sentences=1, inline_cues=bool(cues))
    # The generated trial must work with the same parser as VoiceCtl verify.
    validated = validate_protocol(protocol_from_dict(result))
    try:
        _, details = parse_expression(validated, example)
    except ValueError as error:
        raise ValueError(f"请核对 sample_text 和表达标记。{error}") from error
    if not any(c.isalnum() for c in details["visible"]):
        raise ValueError("sample_text 需要包含可朗读的文字或数字。")
    return result, body, example


def _http(data, mode):
    mapping = dict(options=[], constants={}) | data
    if mapping["audio"] not in ("wav", "pcm_s16le_24000_mono"):
        raise ValueError("http.audio 仅支持 wav 或 pcm_s16le_24000_mono")
    if mode == "none" and ("direction" in data or "neutral" in data):
        raise ValueError("无语气控制时请移除 http.direction 和 http.neutral")
    if "neutral" in data and (not isinstance(data["neutral"], str) or not data["neutral"].strip()):
        raise ValueError("http.neutral 必须为非空默认指令，不需要时移除")
    options, constants = mapping["options"], mapping["constants"]
    if (not isinstance(options, list) or not isinstance(constants, dict)
            or not all(isinstance(v, (str, bool, int, float)) for v in constants.values())):
        raise ValueError("options 填必填字符串字段名列表，constants 仅放公开的字符串、数字或布尔常量")
    fields = [mapping["text"], *options, *constants]
    if mode != "none":
        fields.append(mapping["direction"])
    if any(not isinstance(k, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,62}", k)
           or re.search(r"(?i)password|secret|token|api_?key|authorization|credential|cookie", k) for k in fields):
        raise ValueError("请求字段请使用简单标识符，勿写入凭据")
    if len(set(fields)) != len(fields) or "endpoint" in options:
        raise ValueError("请求字段重复或与 endpoint 冲突")
    return mapping


def _adapter(path):
    source = path.read_text(encoding="utf-8-sig")
    try:
        tree = ast.parse(source)
        compile(tree, "adapter.py", "exec")
    except SyntaxError as error:
        raise ValueError(f"适配器第 {error.lineno} 行语法错误") from error
    if not any(isinstance(cls, ast.ClassDef) and cls.name == "Adapter"
               and any(isinstance(fn, ast.AsyncFunctionDef) and fn.name == "stream_pcm"
                       and any(isinstance(n, ast.Yield) for n in ast.walk(fn)) for fn in cls.body)
               for cls in tree.body):
        raise ValueError("请提供 class Adapter 和异步生成器 stream_pcm(self, piece)")
    return source


def _wheel(module, version, files):
    meta = f"{module}-{version}.dist-info"
    root = Path(__file__).resolve().parent.parent
    license_file = root / "LICENSE"
    if not license_file.is_file() and root.name == "app":
        license_file = root.parent / "LICENSE"
    engine = module.removeprefix("voice_tts_").replace("_", "-")
    members = {f"{module}/{key}": value.encode("utf-8") for key, value in files.items()}
    members[f"{meta}/LICENSE"] = license_file.read_bytes()
    members[f"{meta}/METADATA"] = (f"Metadata-Version: 2.1\nName: {module.replace('_', '-')}\n"
                                   f"Version: {version}\nRequires-Python: >=3.12\n").encode()
    members[f"{meta}/entry_points.txt"] = f"[voice.v1.tts]\n{engine} = {module}:Speaker\n".encode()
    members[f"{meta}/WHEEL"] = b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    record = ""
    for name, data in members.items():
        digest = base64.urlsafe_b64encode(sha256(data).digest()).decode().rstrip("=")
        record += f"{name},sha256={digest},{len(data)}\n"
    members[f"{meta}/RECORD"] = (record + f"{meta}/RECORD,,\n").encode()
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for name, data in members.items():
            archive.writestr(ZipInfo(name), data)
    return buffer.getvalue()


def run(args, parse):
    if args.operation == "init":
        with args.spec.open("x", encoding="utf-8") as file:
            file.write(_json(DRAFT))
        return dict(guidance(str(args.spec)), spec=str(args.spec.resolve()))
    spec = parse(args.spec.read_text(encoding="utf-8-sig"))
    _keys(spec, [*DRAFT, "free_example", "usage"], "插件")
    if type(spec.get("format")) is not int or spec["format"] != 1:
        raise ValueError("请使用 format 1，参考 " + DOC)
    if args.adapter and "http" in spec:
        raise ValueError("自定义适配器请移除 http")
    missing = _missing(spec, bool(args.adapter))
    if missing:
        raise MissingFields(missing)
    engine, version = spec["engine"], spec["version"]
    if (not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", engine) or len(engine) > 48
            or engine in BUILTINS["tts"] or engine == "ming-tiny"):
        raise ValueError("使用未保留的短入口名，限小写英文字母开头、数字和单个连接短横线，最多 48 字符")
    if not re.fullmatch(r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}", version):
        raise ValueError("version 请使用三段数字版本号，例如 0.1.0")
    text = spec.get("sample_text", DRAFT["sample_text"])
    protocol, skill, sample = _expression(engine, spec["protocol"], text, spec.get("free_example"), spec.get("usage", ""))
    files = {"__init__.py": ENTRY, "protocol.json": _json(protocol), "SKILL.md": skill}
    required = []
    if args.adapter:
        files["adapter.py"] = _adapter(args.adapter)
    else:
        mapping = _http(spec["http"], protocol["direction_mode"])
        required = ["endpoint", *mapping["options"]]
        files["http.json"] = _json(mapping)
        files["adapter.py"] = Path(__file__).with_name("tts_http.py").read_text(encoding="utf-8")
    package = "voice-tts-" + engine
    result = dict(engine=engine, package=package, version=version, protocol=protocol, skill=skill,
                  sample=sample, source=spec["source"], requirements=spec["requirements"],
                  required_options=required if not args.adapter else None, missing=[], docs=DOC)
    if args.operation == "build":
        module = package.replace("-", "_")
        data = _wheel(module, version, files)
        args.out.mkdir(parents=True, exist_ok=True)
        path = args.out.resolve() / f"{module}-{version}-py3-none-any.whl"
        with path.open("xb") as file:
            file.write(data)
        group = "tts." + engine
        setup = ["setup", group, "--options", "options.json"]
        result.update(wheel=str(path), sha256=sha256(data).hexdigest(), restart_required=True,
                      install=["plugins", "install", str(path), "--offline"], guide=["guide", "--tts", group],
                      schema=["schema", group], tts_skill=["tts-skill", engine],
                      dry_run=[*setup, "--dry-run"], probe=[*setup, "--verify-only", "--expression", sample],
                      setup=[*setup, "--text", text], verify=["verify", group, "--text", text], undo=["undo", "<undo_id>"],
                      remove=["plugins", "remove", package], rollback=["plugins", "rollback"])
    return result


class MissingFields(ValueError):
    def __init__(self, missing):
        self.missing = missing
        super().__init__("请核对官方文档并补齐 " + "、".join(missing))
