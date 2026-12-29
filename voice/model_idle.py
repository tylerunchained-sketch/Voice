"""Optional, per-instance idle release. Desktop and channel owners share a single timer."""
import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass


current_asr_request = ContextVar("current_asr_request", default=None)


@dataclass(slots=True)
class ASRRequest:
    """One capture worker's interest in the audio, separate from the model lifetime."""
    obsolete: bool = False
    waking: bool = False
    unloaded: bool = False

    async def decode(self, callback, pcm, hint, engine_token):
        # Preserve the chunk callback API, including third-party callbacks that
        # never enter an Engines bank and have no separate wake phase.
        if self.obsolete:
            return []
        token = current_asr_request.set(self)
        try:
            segments = await callback(pcm, hint, engine_token)
            if self.unloaded:
                raise asyncio.CancelledError
            return segments
        except asyncio.CancelledError:
            # A bank unload can revoke a read without retiring the turn.
            # Its final consumer still needs a terminal result or an error.
            if self.unloaded and not self.obsolete:
                raise RuntimeError("识别引擎已卸载，本次转录已停止") from None
            raise
        finally:
            current_asr_request.reset(token)


class IdleModel:
    """Keep the configured adapter identity while its weights or managed child are asleep.

    The bank already serializes actual decode, synthesis, and final retirement.
    Its compatibility probes can overlap synthesis, so hold one lease for each
    user and serialize just the transitions, never an entire speech turn.
    """

    def __init__(self, seconds, start, close, notify):
        self.seconds = seconds
        self._start = start
        self._close = close
        self._notify = notify
        self._timer = self._release = None
        self._transition = asyncio.Lock()
        self._users = 0
        self._state = "ready"
        self._arm()

    @property
    def ready(self):
        return self._state == "ready" and self._release is None

    @property
    def release_failed(self):
        return self._state == "release_failed"

    def _arm(self):
        if self.seconds and not self._users and self.ready:
            self._timer = asyncio.get_running_loop().call_later(self.seconds, self._expire)

    def set_timeout(self, seconds):
        if self.seconds != seconds:
            self._disarm()
            self.seconds = seconds
            self._arm()

    def _disarm(self):
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _expire(self):
        self._disarm()
        if not self._users and self.ready:
            self._release = asyncio.create_task(self._sleep())

    def _status(self, state):
        self._state = state
        self._notify(state)

    async def _sleep(self):
        try:
            await self._close()
        except (Exception, asyncio.CancelledError):
            # Never start a replacement over an unconfirmed process. Only an
            # explicit unload or final retirement should retry the close.
            self._status("release_failed")
        else:
            self._status("sleeping")
        finally:
            self._release = None

    @asynccontextmanager
    async def use(self, prepare=None, *, request=None):
        """Apply the requesting owner's live settings before a cold start."""
        self._disarm()
        self._users += 1
        resumed = False
        try:
            async with self._transition:
                if self._release is not None:
                    await asyncio.shield(self._release)
                if request and request.obsolete:
                    raise asyncio.CancelledError
                if self.release_failed:
                    raise RuntimeError("空闲释放未确认，请先点击卸载，再重新加载。")
                if self._state == "sleeping":
                    if request:
                        request.waking = True
                    self._status("waking")
                    try:
                        await self._start(prepare)
                    except BaseException:
                        # A partially started process can already own a port or VRAM.
                        self._release = asyncio.create_task(self._sleep())
                        await asyncio.shield(self._release)
                        raise
                    finally:
                        if request:
                            request.waking = False
                    self._status("ready")
                    resumed = True
            yield resumed
        finally:
            self._users -= 1
            self._arm()

    async def retire(self):
        self._disarm()
        if self._release is not None:
            await asyncio.shield(self._release)
        if self._state != "sleeping":
            await self._close()
