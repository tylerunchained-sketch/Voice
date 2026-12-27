"""Warm engine lifecycle and compatibility adapters for v1 and streaming plugins."""
import asyncio
from collections import Counter
from contextlib import aclosing, asynccontextmanager
from functools import partial
from dataclasses import replace
import inspect
import itertools
import time

from . import plugins
from .audio import PLAY_RATE, floats, pcm16, read_wav, wav_bytes
from .models import EventKind, StreamEvent
from .environment import selected_access
from .speech_pacing import SentencePause
from .stretch import WSOLAStreamer
from .tts_skill import custom_skill, protocol_for, skill_for


async def invoke(fn, *args, **kwargs):
    """Blocking SDKs finish on a worker thread before their model is reused or closed."""
    if inspect.iscoroutinefunction(fn):
        return await fn(*args, **kwargs)
    task = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
    try:
        result = await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise
    if inspect.isawaitable(result):
        return await result
    return result


async def optional(engine, method, *args):
    fn = getattr(engine, method, None)
    if callable(fn):
        return await invoke(fn, *args)


class Engines:
    """Keep one selection per context and share identical ASR/TTS instances until the last owner leaves."""

    def __init__(self, shared=None):
        self.slots = {}
        self._opening = Counter()
        self._locks = shared._locks if shared else {key: asyncio.Lock() for key in plugins.BUILTINS}
        self._active = shared._active if shared else {}
        self._recognizing = self._locks["asr"]
        self._managed_asr = self._managed_tts = False
        self._synthesis = shared._synthesis if shared else {}
        # Removing a selection prevents new speech. It does not prove that a
        # plugin finished releasing its process or GPU resources.
        self._failed_closes = shared._failed_closes if shared else {"asr": {}, "tts": {}}
        self.generations = shared.generations if shared else itertools.count(1)

    @asynccontextmanager
    async def _select(self, kind):
        # Count this bank's selections, including queued ones. Closing a text-only
        # channel shouldn't wait on an unrelated microphone model in a shared bank.
        self._opening[kind] += 1
        try:
            async with self._locks[kind]:
                yield
        finally:
            self._opening[kind] -= 1
            if not self._opening[kind]:
                del self._opening[kind]

    @staticmethod
    async def _compatible(kind, name, stored, options, engine):
        if (kind, name) == ("tts", "breeze"):
            from .breeze import Breeze, same_server
            if isinstance(engine, Breeze):
                return engine.http.is_running() and same_server(stored, options)
        if stored != options:
            return False
        if kind in ("asr", "tts"):
            check = getattr(engine, "is_running", None)
            if callable(check):
                try:
                    return bool(await invoke(check))
                except Exception:
                    # A failed probe cannot establish that this instance is reusable.
                    return False
        return True

    def update_agent_options(self, spec):
        """The owner serializes this synchronous switch across its conversation drivers."""
        name, stored, engine = self.slots["agent"]
        options = spec.get("options", {})
        changed = {k for k in stored.keys() | options.keys() if stored.get(k) != options.get(k)}
        if (name != spec["name"] or name not in ("cli", "chat_api")
                or not changed <= {"model", "effort", "models", "model_aliases"}):
            raise ValueError("后端变化需要重新加载引擎。")
        engine.options = dict(options)
        self.slots["agent"] = name, dict(options), engine
        return engine

    async def get(self, kind, spec, *, access=None, reset=False, warm_only=False):
        name = spec.get("name")
        if not name:
            raise ValueError(f"请先在设置中启用 {kind.upper()}")
        options = spec.get("options", {})
        async with self._select(kind):
            if kind == "asr":
                self._managed_asr = True
                if not warm_only and self.release_pending(kind):
                    await self._retry_closes(kind, tuple(self._failed_closes[kind].items()))
            if kind == "tts":
                self._managed_tts = True
            current = self.slots.get(kind)
            if current and current[0] == name and not reset:
                if await self._compatible(kind, name, current[1], options, current[2]):
                    self.slots[kind] = name, dict(options), current[2]
                    return current[2]
                if kind == "agent" and name in ("cli", "chat_api"):
                    # Changing a model or level within one provider keeps that session.
                    changed = {k for k in current[1].keys() | options.keys() if current[1].get(k) != options.get(k)}
                    if changed <= {"model", "effort", "models", "model_aliases"}:
                        return self.update_agent_options(spec)
            if warm_only and (current or kind not in ("asr", "tts")):
                raise ValueError("复用检查需要独立的语音引擎上下文。")
            if kind in ("asr", "tts"):
                await self._drop(kind)
                # A probe may yield while another kind updates the shared bank.
                for entry, owners in tuple(self._active.values()):
                    if (not reset and entry[:2] == (kind, name)
                            and (not current or entry[3] is not current[2])
                            and await self._compatible(kind, name, entry[2], options, entry[3])):
                        owners.add(self)
                        self.slots[kind] = name, dict(options), entry[3]
                        return entry[3]
                if warm_only:
                    return None
            return await self._open(kind, name, options, access)

    async def _open(self, kind, name, options, access=None):
        with selected_access(None):
            engine = await invoke(plugins.load, kind, name)
        try:
            with selected_access(None):
                await optional(engine, "configure", dict(options))
            with selected_access(access, component=(kind, name)):
                await optional(engine, "start")
            if kind not in ("asr", "tts"):
                await self._drop(kind)
        except BaseException:
            # Startup may have acquired a process or a port. Keep the lock
            # until cleanup completes, including when shutdown races stop.
            await self._retire_engine(kind, engine)
            raise
        self.slots[kind] = name, dict(options), engine
        if kind in ("asr", "tts"):
            self._active[id(engine)] = ((kind, *self.slots[kind]), {self})
        return engine

    async def replace_asr(self, spec, *, peer=None):
        """Change both idle owners under the decode lock. Never start two models during a swap."""
        if spec is not None and not spec.get("name"):
            raise ValueError("请先在设置中启用 ASR")
        banks = (self, peer) if peer is not None else (self,)
        async with self._select("asr"):
            if any(entry[0] == "asr" and owners.difference(banks) for entry, owners in self._active.values()):
                raise RuntimeError("识别引擎正在试运行，请在完成后重试。")
            keep = None
            if spec:
                name, options = spec["name"], spec.get("options", {})
                for bank in banks:
                    current = bank.slots.get("asr")
                    if (current and current[0] == name
                            and await self._compatible("asr", name, current[1], options, current[2])):
                        keep = current[2]
                        break
            # Retry old failures only. A new failure must reach the panel.
            failed = tuple(self._failed_closes["asr"].items())
            failure = None
            for bank in banks:
                current = bank.slots.get("asr")
                if current and current[2] is not keep:
                    try:
                        await bank._drop("asr")
                    except Exception as error:
                        failure = failure or error
            if failure:
                raise failure
            await self._retry_closes("asr", failed)
            if spec is None:
                return None
            engine = keep if keep is not None else await self._open("asr", name, options)
            for bank in banks:
                bank._managed_asr = True
                bank.slots["asr"] = name, dict(options), engine
                self._active[id(engine)][1].add(bank)
            return engine

    async def _drop(self, kind):
        previous = self.slots.pop(kind, None)
        if not previous:
            return
        engine = previous[2]
        if id(engine) in self._active:
            _, owners = self._active[id(engine)]
            owners.remove(self)
            if owners:
                return
            del self._active[id(engine)]
        await self._retire_engine(kind, engine)

    async def _retire_engine(self, kind, engine):
        # Retain the lock until close finishes. A queued caller must check its own
        # selection again even when a different context still owns the same model.
        async def retire():
            lock = self._synthesis.get(id(engine))
            try:
                if lock:
                    async with lock:
                        await optional(engine, "close")
                else:
                    await optional(engine, "close")
            except (Exception, asyncio.CancelledError) as error:
                if kind in self._failed_closes:
                    self._failed_closes[kind][id(engine)] = engine
                    if isinstance(error, asyncio.CancelledError):
                        label = "合成" if kind == "tts" else "识别"
                        raise RuntimeError(f"{label}引擎取消了资源释放") from error
                raise
            else:
                if kind in self._failed_closes:
                    self._failed_closes[kind].pop(id(engine), None)
            finally:
                self._synthesis.pop(id(engine), None)

        task = asyncio.create_task(retire())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise

    def _require_tts(self, engine):
        if self._managed_tts and ("tts" not in self.slots or self.slots["tts"][2] is not engine):
            raise RuntimeError("合成引擎已切换，本次播报已停止")

    @asynccontextmanager
    async def output_lock(self, engine, *, breeze_options=None):
        self._require_tts(engine)
        async with self._synthesis.setdefault(id(engine), asyncio.Lock()):
            self._require_tts(engine)
            current = self.slots.get("tts")
            if current and current[0] == "breeze":
                from .breeze import Breeze
                if isinstance(engine, Breeze):
                    await engine.select_voice(current[1] if breeze_options is None else breeze_options)
                    self._require_tts(engine)
            yield

    async def _retry_closes(self, kind, failed):
        for key, engine in failed:
            if key not in self._active:
                await self._retire_engine(kind, engine)

    def release_pending(self, kind):
        return bool(self._failed_closes.get(kind))

    def holds_asr(self):
        return bool("asr" in self.slots or self._opening["asr"] or self.release_pending("asr"))

    async def unload(self, kind, *, retry_failed=False):
        async with self._locks[kind]:
            await self._drop(kind)
            if kind in self._failed_closes:
                if retry_failed:
                    await self._retry_closes(kind, tuple(self._failed_closes[kind].items()))
                if self.release_pending(kind):
                    return False
            return not any(entry[0] == kind for entry, _ in self._active.values())

    async def close(self):
        kinds = self.slots.keys() | self._opening.keys()
        results = await asyncio.gather(*(self.unload(key) for key in kinds), return_exceptions=True)
        for error in results:
            if isinstance(error, BaseException):
                raise error

    def _require_asr(self, engine):
        # Direct SDK users can check a standalone decoder without registering it.
        if self._managed_asr and ("asr" not in self.slots or self.slots["asr"][2] is not engine):
            raise RuntimeError("识别引擎已切换，本次转录已停止")

    async def decode_wav(self, engine, data):
        async with self._recognizing:
            self._require_asr(engine)
            return await invoke(engine.transcribe, data)

    async def decode(self, engine, pcm, context=""):
        async with self._recognizing:
            self._require_asr(engine)
            if hasattr(engine, "transcribe_chunk"):
                segments = await invoke(engine.transcribe_chunk, pcm, context)
                if not isinstance(segments, (tuple, list)) or not all(
                    isinstance(item, (tuple, list)) and len(item) == 2 and isinstance(item[1], str)
                    for item in segments
                ):
                    raise ValueError("识别引擎没有返回有效分段")
                return list(segments)
            text = await invoke(engine.transcribe, wav_bytes(pcm))
            if not isinstance(text, str):
                raise ValueError("识别引擎没有返回文本")
            return [("", text.strip())] if text.strip() else []


async def piece_events(turn, first, rest, stream):
    """Attach exact source offsets. A network packet boundary is never a sentence break."""
    offset = 0
    piece = first
    while piece is not None:
        piece = replace(piece, start_byte=offset)
        yield StreamEvent.for_turn(turn, EventKind.SPEAKING, piece=piece)
        async with aclosing(stream(piece)) as packets:
            async for packet in packets:
                if not isinstance(packet, bytes) or len(packet) % 2:
                    raise ValueError("合成引擎返回了不完整的 PCM 音频")
                if not packet:
                    continue
                offset += len(packet)
                yield StreamEvent.for_turn(turn, EventKind.PCM, piece=piece, pcm=packet)
        if offset == piece.start_byte:
            raise ValueError("合成引擎未返回音频")
        yield StreamEvent.for_turn(turn, EventKind.PIECE_DONE, piece=replace(piece, end_byte=offset))
        piece = await anext(rest, None)
    yield StreamEvent.for_turn(turn, EventKind.TTS_DONE)


class Speech:
    """Adapt complete WAV, piece-level PCM and full-duplex TTS to a common playback clock."""

    def __init__(self, bank, engine, speed, *, name: str = ""):
        self.bank = bank
        self.engine = engine
        self.engine_name = name
        self._custom_skill = None
        self.speed = speed
        self.breeze_options = None
        self._leases = {}
        self._closed = False
        self._retired_through = -1

    @property
    def protocol(self):
        name = self.engine_name
        if not name and self.bank and "tts" in self.bank.slots and self.bank.slots["tts"][2] is self.engine:
            name = self.bank.slots["tts"][0]
        return protocol_for(self.engine, name=name, label=plugins.label("tts", name) if name else "")

    def set_skill(self, name, body):
        # Keep this on the session, never on the shared synthesizer.
        self._custom_skill = custom_skill(name, body) if body is not None else None

    @property
    def skill(self):
        name = self.engine_name
        if not name and self.bank and "tts" in self.bank.slots and self.bank.slots["tts"][2] is self.engine:
            name = self.bank.slots["tts"][0]
        if self.engine is not None and self._custom_skill and self._custom_skill.engine == name:
            return self._custom_skill
        return skill_for(self.engine, name=name, label=plugins.label("tts", name) if name else "")

    @staticmethod
    async def _whole_piece(engine, piece):
        data = await invoke(engine.synthesize, piece.text, volume=100, rate=0)
        pcm = await asyncio.to_thread(read_wav, data, PLAY_RATE)
        for i in range(0, len(pcm), 4800):
            yield pcm[i:i + 4800]

    async def stream_turn(self, turn, first, rest, *, direction=None):
        if self._closed or turn.playback_gen_id <= self._retired_through:
            return
        engine = self.engine
        # Snapshot the session's choice before waiting for another speaker.
        async with self.bank.output_lock(engine, breeze_options=self.breeze_options):
            if self._closed or turn.playback_gen_id <= self._retired_through:
                return
            if engine is not self.engine:
                raise RuntimeError("合成引擎已切换，本次播报已停止")
            async with aclosing(self._render(engine, turn, first, rest, direction)) as stream:
                async for event in stream:
                    if self._closed or turn.playback_gen_id <= self._retired_through:
                        return
                    yield event

    async def _render(self, engine, turn, first, rest, direction):
        generation = next(self.bank.generations)
        lease = engine, generation
        source = replace(turn, playback_gen_id=generation)
        exhausted = finished = False
        requested, rendered = 1, 0

        async def remaining():
            nonlocal requested, exhausted
            async for item in rest:
                requested += 1
                yield item
            exhausted = True

        if hasattr(engine, "stream_turn"):
            events = engine.stream_turn(source, first, remaining(), direction=direction)
        else:
            stream = getattr(engine, "stream_pcm", partial(self._whole_piece, engine))
            events = piece_events(source, first, remaining(), stream)
        pace = SentencePause(protocol=self.protocol)
        first_frame_at = None
        previous = ""
        stretcher = None
        offset = 0
        self._leases[turn.playback_gen_id] = lease
        try:
            async with aclosing(events):
                async for event in events:
                    if self._leases.get(turn.playback_gen_id) is not lease:
                        return
                    if event.playback_gen_id != generation or event.turn_id != turn.turn_id:
                        continue
                    event = replace(event, playback_gen_id=turn.playback_gen_id)
                    if event.kind == EventKind.SPEAKING:
                        if stretcher is not None or event.piece is None or rendered >= requested:
                            raise ValueError("合成引擎的分句标记有误")
                        piece = replace(event.piece, start_byte=offset)
                        pace.between(previous, piece.text, PLAY_RATE)
                        stretcher = WSOLAStreamer(PLAY_RATE, self.speed, pace_long_sigh=piece.pace_long_sigh)
                        yield replace(event, piece=piece)
                    elif event.kind in (EventKind.PCM, EventKind.PIECE_DONE):
                        if stretcher is None:
                            raise ValueError("合成引擎缺少分句开始标记")
                        done = event.kind == EventKind.PIECE_DONE
                        if not done and first_frame_at is None and event.pcm:
                            first_frame_at = time.monotonic()
                        audio = stretcher.flush() if done else stretcher.process(floats(event.pcm))
                        if audio.size:
                            data = pcm16(pace.process(audio))
                            if data:
                                offset += len(data)
                                yield StreamEvent.for_turn(turn, EventKind.PCM, piece=piece, pcm=data,
                                                           first_frame_at=first_frame_at)
                        if done:
                            if offset == piece.start_byte:
                                raise ValueError("合成引擎没有返回本句音频")
                            rendered += 1
                            previous = piece.text
                            stretcher = None
                            yield replace(event, piece=replace(piece, end_byte=offset))
                            gap_ms = (pace.gap_frames + pace.adjustment) * 1000 / PLAY_RATE
                            yield StreamEvent.for_turn(turn, EventKind.PLAYBACK_BOUNDARY, piece=piece,
                                                       gap_ms=gap_ms if rendered > 1 else None,
                                                       position_ms=piece.start_byte / 48, end_ms=offset / 48)
                    elif event.kind == EventKind.TTS_DONE:
                        if stretcher is not None or not exhausted or requested != rendered:
                            raise ValueError("合成引擎未读完全部文本就结束了")
                        finished = True
                        yield event
                        return
                    else:
                        yield event
        finally:
            if self._leases.pop(turn.playback_gen_id, None) is not None and not finished:
                await optional(engine, "cancel_and_retire", generation)

    async def cancel_and_retire(self, gen_id):
        self._retired_through = max(self._retired_through, gen_id)
        lease = self._leases.pop(gen_id, None)
        if lease is not None:
            engine, generation = lease
            return bool(await optional(engine, "cancel_and_retire", generation))
        return False

    async def close(self):
        self._closed = True
        for gen_id in list(self._leases):
            await self.cancel_and_retire(gen_id)


class Driver:
    """Conversation adapter. Device sessions own their model, the bank owns its lifetime."""
    def __init__(self, engine):
        self.engine = engine

    async def stream_turn(self, turn, user_input, *, prompt=None, interaction=None):
        if interaction:
            interaction.validate()
        if interaction and hasattr(self.engine, "stream_context"):
            stream = self.engine.stream_context(turn, user_input, prompt=prompt, interaction=interaction)
        elif interaction and interaction.images:
            raise ValueError("所选对话引擎不接受视觉输入。")
        elif hasattr(self.engine, "stream_turn"):
            stream = self.engine.stream_turn(turn, user_input, prompt=prompt)
        elif hasattr(self.engine, "stream_reply"):
            stream = self.engine.stream_reply(prompt or user_input)
        else:
            reply = await invoke(self.engine.reply, prompt or user_input)
            if not isinstance(reply, str) or not reply.strip():
                raise ValueError("Agent 未返回有效文字")
            yield reply
            return
        async with aclosing(stream):
            async for delta in stream:
                if not isinstance(delta, str):
                    raise ValueError("Agent 返回了无效的文字分块")
                yield delta

    async def interrupt_turn(self, turn_id):
        return bool(await optional(self.engine, "interrupt_turn", turn_id))

    async def close(self):
        pass
