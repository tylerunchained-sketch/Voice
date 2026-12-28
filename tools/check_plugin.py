"""Check an installed Voice plugin. Samples are opt-in. Channels stay disconnected."""
import argparse
import asyncio
from contextlib import aclosing
import inspect
import json
from pathlib import Path
import sys

if __name__ == "__main__" and not sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from voice import plugins


# Priority and calling conventions match Engines, Speech, Driver and ChannelSession.
CALLS = {
    "asr": {"transcribe_chunk": (2, ()), "transcribe": (1, ())},
    "tts": {"stream_turn": (3, ("direction",)), "stream_pcm": (1, ()),
            "synthesize": (1, ("volume", "rate"))},
    "agent": {"stream_turn": (2, ("prompt",)), "stream_reply": (1, ()), "reply": (1, ())},
    "extension": {"open": (1, ("options", "identity"))},
    "channel": {"events": (0, ()), "deliver": (1, ())},
}
STREAMS = {"stream_turn", "stream_reply", "stream_context", "stream_pcm", "events", "attachment_chunks"}
FIELD_TYPES = {"string", "text", "file", "directory", "int", "float", "bool", "choice"}


def check_method(engine, name, nargs, keywords=()):
    method = getattr(engine, name)
    if not callable(method):
        raise TypeError(f"{name} 必须是可调用的方法")
    if name in STREAMS and (inspect.iscoroutinefunction(method) or inspect.isgeneratorfunction(method)):
        raise TypeError(f"{name} 必须直接返回支持 aclose() 的异步迭代器")
    try:
        signature = inspect.signature(method)
    except (ValueError, TypeError):
        return  # Some native functions have no inspectable signature.
    try:
        signature.bind(*([None] * nargs), **dict.fromkeys(keywords))
    except TypeError as error:
        raise TypeError(f"{name} 参数不兼容，{error}") from error


def check_fields(fields):
    json.dumps(fields, allow_nan=False)
    keys = []
    for field in fields:
        if not isinstance(field, dict) or not isinstance(field.get("key"), str) or not field["key"].strip():
            raise ValueError("fields() 中的每一项都需要非空字符串 key")
        key = field["key"]
        if key in keys:
            raise ValueError(f"重复的设置项 {key}")
        keys.append(key)
        kind = field.get("type", "string")
        if kind not in FIELD_TYPES:
            raise ValueError(f"{key} 的字段类型不受支持")
        if kind == "choice":
            choices = field.get("choices")
            if not choices or not all(
                isinstance(pair, (list, tuple)) and len(pair) == 2 and isinstance(pair[0], str)
                for pair in choices
            ):
                raise ValueError(f"{key} 的 choices 需要由展示名和值组成的选项对")
        if kind in ("int", "float") and field.get("min", -999999) > field.get("max", 999999):
            raise ValueError(f"{key} 的最小值大于最大值")
    return keys


def check_contract(kind, name):
    engine = plugins.load(kind, name)
    methods = [key for key in CALLS[kind] if hasattr(engine, key)]
    if not methods:
        raise TypeError("需要实现以下方法之一：" + "、".join(CALLS[kind]))
    for method in methods:
        check_method(engine, method, *CALLS[kind][method])
    if kind == "extension":
        if not inspect.iscoroutinefunction(engine.open):
            raise TypeError("扩展的 open 必须为异步方法")
        for key, count in (("manage", 2), ("panel", 0)):
            if hasattr(engine, key):
                check_method(engine, key, count, ("options", "identity"))
                methods.append(key)
    if kind == "agent" and hasattr(engine, "stream_context"):
        check_method(engine, "stream_context", 2, ("prompt", "interaction"))
        methods.append("stream_context")
    optional = {"fields": 0, "configure": 1, "start": 0, "close": 0}
    optional.update({"agent": {"interrupt_turn": 1},
                     "asr": {"asr_protocol": 0, "asr_skill": 0},
                     "tts": {"cancel_and_retire": 1, "tts_protocol": 0, "tts_skill": 0},
                     "channel": {"send_event": 1, "attachment_chunks": 2, "attachment_link": 2}}.get(kind, {}))
    for method, nargs in optional.items():
        if hasattr(engine, method):
            check_method(engine, method, nargs)
    if hasattr(engine, "fields") and inspect.iscoroutinefunction(engine.fields):
        raise TypeError("fields() 必须同步返回配置项")
    fields = list(engine.fields()) if hasattr(engine, "fields") else []
    report = {"kind": kind, "name": name, "methods": methods, "fields": check_fields(fields)}
    if kind == "channel":
        from voice.channel_api import capabilities
        report["capabilities"] = sorted(capabilities(engine, name))
    if kind == "asr":
        from voice.asr_skill import protocol_for as asr_protocol_for, skill_for as asr_skill_for

        display = plugins.label("asr", name)
        protocol = asr_protocol_for(engine, name=name, label=display)
        skill = asr_skill_for(engine, name=name, label=display, strict=True)
        report["asr_protocol"] = protocol.to_dict()
        if skill is not None:
            report["asr_skill_revision"] = skill.revision
    if kind == "tts":
        from voice.tts_skill import protocol_for, skill_for

        display = plugins.label("tts", name)
        protocol = protocol_for(engine, name=name, label=display)
        if protocol.direction_mode != "none" and not {"stream_turn", "stream_pcm"}.intersection(methods):
            raise ValueError("声明语气控制的插件需要实现 stream_pcm 或 stream_turn，synthesize 只能接收正文。")
        skill = skill_for(engine, name=name, label=display, strict=True)
        report["tts_protocol"] = protocol.to_dict()
        if skill is not None:
            report["tts_skill_revision"] = skill.revision
    return report


async def check_sample(kind, name, options, *, text=None, wav=None):
    if kind in ("channel", "extension"):
        raise ValueError("检查器不连接渠道或启动扩展")

    from voice.engines import Driver, Engines, Speech
    from voice.models import CaptureSource, EventKind, PlaybackSink, SpeechPiece, TurnEnvelope

    async def rest():
        for piece in ():
            yield piece

    bank = Engines()
    try:
        engine = await bank.get(kind, dict(name=name, options=options))
        turn = TurnEnvelope("check", 1, CaptureSource.DESKTOP_TEXT, "demo", "", PlaybackSink.NONE)
        if kind == "asr":
            from voice.capture import transcribe_file

            result = await transcribe_file(bank, engine, wav.read_bytes(), lambda _: None)
            return {"characters": len(result)}
        if kind == "agent":
            async with aclosing(Driver(engine).stream_turn(turn, text)) as parts:
                chunks = [part async for part in parts]
            if not "".join(chunks).strip():
                raise ValueError("Agent 没有返回文字")
            return {"chunks": len(chunks), "characters": sum(map(len, chunks))}
        if kind == "tts":
            speech = Speech(bank, engine, lambda: 1.0)
            size = 0
            done = False
            async with aclosing(speech.stream_turn(turn, SpeechPiece(text, index=0), rest())) as events:
                async for event in events:
                    if done:
                        raise ValueError("TTS_DONE 之后仍有事件")
                    if event.kind == EventKind.PCM:
                        size += len(event.pcm)
                    elif event.kind == EventKind.ERROR:
                        raise ValueError("合成引擎返回错误事件")
                    elif event.kind == EventKind.TTS_DONE:
                        done = True
            if not (done and size):
                raise ValueError("合成引擎没有返回有效音频和 TTS_DONE")
            return {"samples": size // 2, "sample_rate": 24000}
        raise ValueError("未知的插件类型")
    finally:
        await bank.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description="检查 Voice 插件入口、签名和设置。默认不启动引擎。")
    parser.add_argument("kind", choices=CALLS)
    parser.add_argument("name", help="面板使用的入口点名")
    parser.add_argument("--options", type=Path, help="样例运行时的设置文件，UTF-8 JSON 对象")
    parser.add_argument("--model", type=Path, help="样例运行时设置 model 字段")
    parser.add_argument("--text", help="实际调用所选 TTS 或 Agent，可能访问插件配置的服务")
    parser.add_argument("--wav", type=Path, help="实际调用所选 ASR，可能访问插件配置的服务")
    args = parser.parse_args(argv)
    if args.wav and args.kind != "asr":
        parser.error("--wav 只适用于 asr")
    if args.text is not None and (args.kind not in ("agent", "tts") or not args.text.strip()):
        parser.error("--text 只适用于 agent 或 tts，请提供非空文字")
    if (args.options or args.model) and not (args.text or args.wav):
        parser.error("样例设置需与 --text 或 --wav 一起使用")
    try:
        report = check_contract(args.kind, args.name)
        if args.text or args.wav:
            options = json.loads(args.options.read_text(encoding="utf-8-sig")) if args.options else {}
            if not isinstance(options, dict):
                raise ValueError("设置文件必须是 JSON 对象")
            if args.model:
                options["model"] = str(args.model)
            report["sample"] = asyncio.run(check_sample(
                args.kind, args.name, options, text=args.text, wav=args.wav
            ))
    except Exception as error:
        print(f"{args.kind}/{args.name} 检查失败，{error or type(error).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
