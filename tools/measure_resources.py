"""Measure Voice in fresh processes without opening a device, profile or channel.

Run with the same interpreter on two checkouts. Only the source tree selected by
--source changes. Output is newline-delimited JSON suitable for comparing medians.
No model runs unless --qwen-cpu points to an installed, public ONNX model.
"""
import argparse
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time
import wave

import psutil


def resources(process):
    info = process.memory_info()
    return dict(rss_mib=round(info.rss / 2**20, 2), private_mib=round(info.private / 2**20, 2),
                peak_rss_mib=round(info.peak_wset / 2**20, 2),
                peak_private_mib=round(info.peak_pagefile / 2**20, 2),
                threads=process.num_threads(), handles=process.num_handles())


def worker():
    start = time.perf_counter()
    with subprocess.Popen([sys.executable, "-B", "-m", "voice.runtime"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW) as child:
        try:
            if json.loads(child.stdout.readline()) != {"event": "ready"}:
                raise RuntimeError("Worker did not become ready")
            elapsed = time.perf_counter() - start
            # A venv python.exe can be a tiny launcher that just waits for CPython.
            root = psutil.Process(child.pid)
            process = max([root, *root.children(recursive=True)], key=lambda p: p.memory_info().rss)
            cpu = process.cpu_times()
            return dict(ready_ms=round(elapsed * 1000, 2),
                        cpu_ms=round((cpu.user + cpu.system) * 1000, 2), **resources(process))
        finally:
            child.communicate(b'{"action":"exit"}\n', timeout=15)
            if child.returncode:
                raise RuntimeError(f"Worker exited with {child.returncode}")


def fixture(path, seconds, rate, channels):
    # Use non-constant, repeatable samples. Retain just one second in the producer.
    raw = (bytes(range(251)) * (rate * channels * 2 // 251 + 1))[:rate * channels * 2]
    with wave.open(str(path), "wb") as wav:
        wav.setparams((channels, 2, rate, 0, "NONE", ""))
        for _ in range(seconds):
            wav.writeframesraw(raw)


def transcribe(path):
    start = time.perf_counter()
    import asyncio
    import zlib

    from voice import environment
    if hasattr(environment, "configure_audio_worker"):
        environment.configure_audio_worker()
    from voice.runtime import Runtime

    class Checksum:
        size = crc = chunks = 0

        async def transcribe_chunk(self, audio, context):
            self.crc = zlib.crc32(audio, self.crc)
            self.size += len(audio)
            self.chunks += 1
            return [("", "ok")]

    async def run():
        runtime = Runtime(lambda event: None)
        decoder = Checksum()
        runtime.bank.slots["asr"] = ("checksum", {}, decoder)
        try:
            tick, cpu = time.perf_counter(), time.process_time()
            await runtime.execute(dict(action="transcribe", path=path, asr=dict(name="checksum")))
            return dict(wall_ms=round(1000 * (time.perf_counter() - tick), 2),
                        cpu_ms=round(1000 * (time.process_time() - cpu), 2),
                        pcm_bytes=decoder.size, crc32=decoder.crc, chunks=decoder.chunks)
        finally:
            await runtime.close()

    # Include the first-use cost of any lazy import in cold_ms, and separate
    # steady-state processing from that one-off expense.
    cold = asyncio.run(run())
    first_ms = round(1000 * (time.perf_counter() - start), 2)
    result = asyncio.run(run())
    for key in ("pcm_bytes", "crc32", "chunks"):
        if cold[key] != result[key]:
            raise RuntimeError("Non-repeatable output")
    return dict(first_with_imports_ms=first_ms, cold_ms=cold["wall_ms"], **result, **resources(psutil.Process()))


def capture_controller(chunk_asr=None):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from voice import environment
    if hasattr(environment, "configure_audio_worker"):
        environment.configure_audio_worker()
    from voice.controller import SessionController

    sink = SimpleNamespace(close=AsyncMock(), cancel_and_retire=AsyncMock(), stop=Mock())
    return SessionController(asr=AsyncMock(), chunk_asr=chunk_asr, drivers={"test": sink}, output=sink, tts=sink)


def frontend(seconds, *, speech):
    """Feed 32 ms microphone packets back-to-back, without a device or final ASR."""
    import asyncio

    async def run():
        ctrl = capture_controller()
        from voice.audio_frontend import CPUAudioFrontend, EnergyVAD

        audio = CPUAudioFrontend(ctrl, vad=EnergyVAD())
        packet = (1000 if speech else 0).to_bytes(2, "little") * 512
        size = seconds * 32000
        try:
            tick, cpu = time.perf_counter(), time.process_time()
            for start in range(0, size, len(packet)):
                await audio.feed_pcm(packet[:size - start])
            wall_ms = 1000 * (time.perf_counter() - tick)
            cpu_ms = 1000 * (time.process_time() - cpu)
            captured = len(ctrl._active.audio) if ctrl.active_turn else 0
            if captured != (size if speech else 0):
                raise RuntimeError("Unexpected audio capture length")
            return dict(wall_ms=round(wall_ms, 2), cpu_ms=round(cpu_ms, 2),
                        pcm_bytes=size, captured_bytes=captured, **resources(psutil.Process()))
        finally:
            await audio.close()
            await ctrl.close()

    return asyncio.run(run())


async def live_capture(seconds):
    """Measure retained PCM when a chunk decoder keeps up with a continuous turn."""
    import zlib

    from voice.models import CaptureSource

    decoded = crc = chunks = 0

    async def decode(pcm, hint, token):
        nonlocal decoded, crc, chunks
        decoded += len(pcm)
        crc = zlib.crc32(pcm, crc)
        chunks += 1
        return []

    ctrl = capture_controller(decode)
    try:
        turn = await ctrl.begin_capture(CaptureSource.MICROPHONE)
        active = ctrl._active
        expected = peak = 0
        for index in range(seconds):
            packet = (1000 + index % 29000).to_bytes(2, "little") * 16000
            expected = zlib.crc32(packet, expected)
            await ctrl.append_audio(turn, packet, source=turn.capture_source)
            peak = max(peak, len(active.audio))
            if worker := active.asr_worker:
                await worker
        retained = len(active.audio)
        await ctrl.end_utterance(turn, semantic_eou=True)
        await active.asr_worker
        if decoded != seconds * 32000 or crc != expected:
            raise RuntimeError("Live ASR received different PCM")
        return dict(pcm_bytes=decoded, crc32=crc, chunks=chunks, peak_pcm_bytes=peak,
                    retained_pcm_bytes=retained, **resources(psutil.Process()))
    finally:
        await ctrl.close()


def playback(seconds):
    """Simulate DAC timestamps without querying the cursor until the end of a reading."""
    from types import SimpleNamespace

    from voice import environment
    if hasattr(environment, "configure_audio_worker"):
        environment.configure_audio_worker()
    import numpy as np
    from voice.playback import _PCPlaybackBuffer

    buffer = _PCPlaybackBuffer(1, lambda: 1.0, lambda: True)
    packet = np.full(240, 0.25, np.float32)
    out = np.empty((240, 1), np.float32)
    times = SimpleNamespace()
    cpu = time.process_time()
    for i in range(seconds * 100):
        times.currentTime = 1 + i / 100
        times.outputBufferDacTime = times.currentTime + 0.025
        buffer.append(packet, 24000, times.currentTime)
        buffer.fill(out, len(out), 24000, times)
    retained = len(buffer.scheduled)
    before = resources(psutil.Process())
    tick = time.perf_counter()
    cursor = buffer.position(times.currentTime)
    query_us = round(1e6 * (time.perf_counter() - tick), 2)
    if abs(cursor - (seconds * 1000 - 35)) > 0.001:
        raise RuntimeError("Playback cursor drifted")
    return dict(cpu_ms=round(1000 * (time.process_time() - cpu), 2),
                pending_timestamps=retained, query_us=query_us, **before)


def terms():
    """Exercise the optional phonetic matcher on a repeatable set of shared syllables."""
    import random
    from voice.asr_terms import select

    corpus = ("今天的阳光很好，我们一起去公园散步，晚上再到城市图书馆，找一找科普读物。"
              "重庆银行对面的咖啡店旁边有个鲜花市场，大家通常在周末约朋友来聚会。")
    letters = "".join(c for c in corpus if c.isalnum())
    rng = random.Random(337)
    words = ["".join(rng.choices(letters, k=rng.randrange(2, 12))) for _ in range(240)]
    result = {}
    for size, repeat in ((45, 1), (240, 2)):
        value = "\n".join(words[:size] + ["重庆银行", "城市图书馆", "鲜花市场", "花店咖啡厅"])
        phrase = corpus * repeat
        expected = select(phrase, value)
        start = time.perf_counter()
        for _ in range(6):
            if select(phrase, value) != expected:
                raise RuntimeError("Non-repeatable term matching")
        result[f"terms_{size + 4}_ms"] = round(1000 * (time.perf_counter() - start) / 6, 3)
    return result


def qwen_cpu(model, folder, seconds, stock):
    """Compare a plain Sherpa CPU session and the Voice preset on the same in-memory SAPI audio."""
    import zlib
    from voice import environment
    if hasattr(environment, "configure_audio_worker"):
        environment.configure_audio_worker()
    from voice.asr_chunks import split_pcm_chunks
    from voice.audio import read_wav
    from voice.qwen_asr import QwenRecognizer
    from voice.windows import SystemVoice

    speaker = SystemVoice()
    choices = speaker.fields()[0]["choices"]
    selected = next((token for title, token in choices if "Chinese" in title), "")
    speaker.configure({"voice": selected})
    sentence = "现在是语音输入测试。" if selected else "We will meet at the train station."
    short = read_wav(speaker.synthesize(sentence, volume=95, rate=0))
    block = (short + bytes(320000))[:320000]
    chunks = split_pcm_chunks((block * ((seconds + 9) // 10))[:seconds * 32000], sample_width=2)
    provider = "cpu"
    if stock:
        blank = folder / "stock.conf"
        blank.write_text("# Use the runtime defaults.\n", encoding="ascii")
        provider = "cpu:" + str(blank)
    engine = QwenRecognizer()
    engine.configure(dict(model=str(model), provider=provider, threads=4))
    try:
        engine.start()
        for _ in range(6):
            engine.transcribe_chunk(short, "")
        start, cpu = time.perf_counter(), time.process_time()
        transcript = [engine.transcribe_chunk(chunk, "") for chunk in chunks]
        elapsed, used = time.perf_counter() - start, time.process_time() - cpu
        if not any(transcript):
            raise RuntimeError("Empty recognition result")
        return dict(chunks=len(chunks), crc32=zlib.crc32(json.dumps(transcript).encode()),
                    wall_ms=round(1000 * elapsed, 2), cpu_ms=round(1000 * used, 2),
                    **resources(psutil.Process()))
    finally:
        engine.close()


def panel(folder, *, replies=False):
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    start = time.perf_counter()
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication
    from voice.desktop import VoicePanel, apply_app_theme

    app = QApplication([])
    apply_app_theme(app)
    window = VoicePanel(QSettings(str(folder / "test.ini"), QSettings.Format.IniFormat))
    window.show()
    app.processEvents()
    result = dict(ready_ms=round(1000 * (time.perf_counter() - start), 2), **resources(psutil.Process()))
    if replies:
        # Real Qt widgets and real event handlers, no speech, channel or agent.
        window.show_page("chat")
        window.action = "chat"
        window._refresh()
        app.processEvents()
        tick, cpu = time.perf_counter(), time.process_time()
        for i in range(1024):
            event = dict(id=1, event="reply", text="字", turn=i // 64)
            window._event(event)
            window._channel_event(event)
            if i % 32 == 31:
                app.processEvents()
        for box in (window.messages, window.channel_messages):
            text = box.toPlainText()
            if text.count("字") != 1024 or text.count("Agent") != 16:
                raise RuntimeError("Incorrect reply stream")
        result = dict(wall_ms=round(1000 * (time.perf_counter() - tick), 2),
                      cpu_ms=round(1000 * (time.process_time() - cpu), 2), **resources(psutil.Process()))
        window.action = None
    window.shutdown()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cases = ("worker", "panel", "mono", "stereo", "silence", "speech", "live", "playback", "replies", "terms")
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--seconds", type=int, default=180)
    parser.add_argument("--case", choices=cases, action="append")
    parser.add_argument("--qwen-cpu", type=Path, help="Compare Sherpa CPU defaults and Voice using this local model")
    parser.add_argument("--stock", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--child", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.repeat < 1 or args.seconds < 1:
        parser.error("repeat and seconds must be positive")
    if args.qwen_cpu and (args.case or not args.qwen_cpu.is_dir()):
        parser.error("--qwen-cpu requires an extracted model directory and runs separately from --case")
    if args.child:
        sys.path.insert(0, str(Path.cwd()))
        if args.qwen_cpu:
            result = qwen_cpu(args.qwen_cpu, args.child, args.seconds, args.stock)
        elif args.case == ["worker"]:
            result = worker()
        elif args.case in (["panel"], ["replies"]):
            result = panel(args.child, replies=args.case == ["replies"])
        elif args.case in (["silence"], ["speech"]):
            result = frontend(args.seconds, speech=args.case == ["speech"])
        elif args.case == ["live"]:
            import asyncio
            result = asyncio.run(live_capture(args.seconds))
        elif args.case == ["playback"]:
            result = playback(args.seconds)
        elif args.case == ["terms"]:
            result = terms()
        else:
            result = transcribe(str(args.child / "test.wav"))
        print(json.dumps(result))
        return

    qwen_crcs = set()
    for case in (("sherpa-default", "voice-cpu") if args.qwen_cpu else args.case or cases):
        with tempfile.TemporaryDirectory() as folder:
            if case in ("mono", "stereo"):
                rate, channels = (16000, 1) if case == "mono" else (48000, 2)
                fixture(Path(folder) / "test.wav", args.seconds, rate, channels)
            samples = []
            for _ in range(args.repeat):
                command = [sys.executable, "-B", str(Path(__file__).resolve()),
                           "--seconds", str(args.seconds), "--child", folder]
                if args.qwen_cpu:
                    command.extend(["--qwen-cpu", str(args.qwen_cpu.resolve())])
                    if case == "sherpa-default":
                        command.append("--stock")
                else:
                    command.extend(["--case", case])
                result = json.loads(subprocess.check_output(command, cwd=args.source, timeout=180 + args.seconds))
                if args.qwen_cpu:
                    qwen_crcs.add(result["crc32"])
                    if len(qwen_crcs) > 1:
                        raise RuntimeError("Recognition output differed across CPU trials")
                if case in ("mono", "stereo") and result["pcm_bytes"] != args.seconds * 32000:
                    raise RuntimeError("Incorrect PCM frame count")
                samples.append(result)
            median = {key: statistics.median(row[key] for row in samples) for key in samples[0]}
            print(json.dumps(dict(case=case, runs=len(samples), **median)), flush=True)


if __name__ == "__main__":
    main()
