"""Exercise the real ASR/TTS interface in memory. No microphone, speaker, clipboard, agent or chat."""
import asyncio
from contextlib import aclosing, redirect_stdout
import json
import os
from pathlib import Path
import sys
import time


def _sample_audio(language):
    from .windows import SystemVoice

    generator = SystemVoice()
    voices = generator.fields()[0]["choices"]
    preferences = (("Chinese", "中文", "普通话") if language == "zh" else ("English", "英语"))
    selected = next((value for title, value in voices if any(k in title for k in preferences)), "")
    generator.configure({"voice": selected})
    text = "现在是语音输入测试。" if language == "zh" and selected else "The quick brown fox jumps over the lazy dog."
    return generator.synthesize(text, volume=100, rate=0)


def _expression(protocol, text):
    import re
    from .voice_protocol import VoiceProtocolParser

    # Accept only the speech annotations under test, never session directives.
    tags = re.findall(r"<!--(.*?)-->", text, re.S)
    if (text.count("<!--") != len(tags) or text.count("-->") != len(tags)
            or not all(protocol.accepts_comment(tag) for tag in tags)):
        raise ValueError("试读只接受当前引擎声明的 tone 和 cue 注释，请先查询 tts-skill。")
    parser = VoiceProtocolParser(protocol=protocol)
    chunks = [parser.feed(text), parser.finish()]
    pieces = [piece for chunk in chunks for piece in chunk.pieces]
    if len(pieces) != 1:
        raise ValueError("请提供一个可朗读的短句。")
    piece, = pieces
    tones = [tone for tag in tags if (tone := protocol.resolve_tone(tag))]
    cues = [cue for tag in tags if (cue := protocol.cue_directive(tag))]
    # Some native engines map several performance cues onto one spoken tag.
    spoken_cues = [reaction.tag if (reaction := protocol.reaction_for(cue)) else cue for cue in cues]
    if ((tones and (len(tones) != 1 or tones[0] != (piece.direction, 1)))
            or any(cue not in piece.text for cue in spoken_cues)):
        raise ValueError("表达标记未按预期解析，请仅在句首指定一次语气，在发声处使用标签。")
    return piece, dict(visible="".join(chunk.visible for chunk in chunks), spoken=piece.text,
                       direction=piece.direction)


async def _speak(bank, engine, text, tick, *, expression=None):
    import numpy as np

    from .audio import PLAY_RATE, floats
    from .engines import Speech
    from .models import CaptureSource, EventKind, PlaybackSink, SpeechPiece, TurnEnvelope

    async def rest():
        for piece in ():
            yield piece

    turn = TurnEnvelope("check", 1, CaptureSource.DESKTOP_TEXT, "test", "", PlaybackSink.NONE)
    speech = Speech(bank, engine, lambda: 1.)
    first = None
    samples = 0
    peak = 0.
    done = False
    details = {}
    try:
        piece = SpeechPiece(text, index=0)
        if expression is not None:
            piece, details = _expression(speech.protocol, expression)
            if piece.direction and not any(callable(getattr(engine, method, None))
                                           for method in ("stream_turn", "stream_pcm")):
                raise ValueError("此插件的 synthesize 接口无法传递语气，请实现 stream_pcm 或 stream_turn。")
        async with aclosing(speech.stream_turn(turn, piece, rest(), direction=piece.direction)) as events:
            async for e in events:
                if done or e.kind == EventKind.ERROR:
                    raise ValueError("合成未正常结束。")
                if e.kind == EventKind.PCM and e.pcm:
                    if first is None:
                        first = round((time.monotonic() - tick) * 1000)
                    audio = floats(e.pcm)
                    samples += audio.size
                    peak = max(peak, float(np.abs(audio).max()))
                if e.kind == EventKind.TTS_DONE:
                    done = True
    finally:
        await speech.close()
    if not done or not samples or not peak:
        raise ValueError("没有生成有效语音，请检查音色、语言和模型。")
    return dict(samples=samples, sample_rate=PLAY_RATE, duration_ms=round(samples / PLAY_RATE * 1000),
                first_audio_ms=first, peak=round(peak, 5), **details)


async def run(request, *, shared=None):
    from .engines import Engines

    kind = request["kind"]
    if kind not in ("asr", "tts"):
        raise ValueError("试运行只支持 ASR 和 TTS。")
    spec = request["spec"]
    language = request.get("language") or "en"
    bank = Engines(shared=shared)
    start = time.monotonic()
    try:
        engine = await bank.get(kind, spec, warm_only=shared is not None)
        if engine is None:
            return None
        tick = time.monotonic()
        if kind == "asr":
            from .capture import transcribe_file

            wav = request.get("wav")
            if wav:
                audio = Path(wav)
            else:
                try:
                    audio = await asyncio.to_thread(_sample_audio, language)
                except Exception as error:
                    raise ValueError("Windows 系统语音无法生成测试样音。请用 --wav 指定同语言的测试 WAV，"
                                     "无需启用或安装 TTS 模型。") from error
            text = (await transcribe_file(bank, engine, audio, lambda _: None)).strip()
            if not text:
                raise ValueError("识别结果为空，请检查模型语言，或用 --wav 指定同语言的测试音频。")
            expected = request.get("expect")
            if expected and expected.casefold() not in text.casefold():
                raise ValueError("识别结果未包含预期文字，原选择保持不变。")
            stats = dict(characters=len(text), source="file" if wav else "synthetic", matched=True if expected else None)
            if not wav:
                stats["transcript"] = text
        else:
            demo = "你好，这是一段语音合成测试。" if language == "zh" else "This is a voice test."
            stats = await _speak(bank, engine, request.get("text") or demo, tick, expression=request.get("expression"))
        return dict(engine=kind + "." + spec["name"], reused=shared is not None, load_ms=round((tick - start) * 1000),
                    total_ms=round((time.monotonic() - start) * 1000), **stats)
    finally:
        await bank.close()


async def isolated(request, timeout):
    from .agents import pipe_process, read_message, write_message
    from .service import interpreter

    command = [interpreter(), "-B", "-X", "utf8", "-m", "voice.probe"]
    try:
        async with asyncio.timeout(timeout):
            async with pipe_process(command, Path.cwd()) as child:
                await write_message(child, request)
                try:
                    response = await read_message(child)
                except RuntimeError as error:
                    raise RuntimeError("引擎试运行进程退出，请检查模型、运行库和内存。") from error
    except TimeoutError as error:
        raise ValueError("引擎试运行超时，已回收试运行进程。可用 --timeout 调整等待秒数。") from error
    if "error" in response:
        raise ValueError(response["error"])
    return response["result"]


def main():
    # Native inference libraries may print directly to file descriptor 1.
    output = os.fdopen(os.dup(sys.stdout.fileno()), "wb")
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    with redirect_stdout(sys.stderr):
        try:
            result = dict(result=asyncio.run(run(json.loads(sys.stdin.buffer.readline()))))
        except Exception as error:
            result = dict(error=str(error) or type(error).__name__)
    output.write(json.dumps(result).encode("ascii") + b"\n")
    output.flush()


if __name__ == "__main__":
    from .environment import configure_audio_worker

    configure_audio_worker()
    main()
