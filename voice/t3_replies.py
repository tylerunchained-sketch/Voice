"""Read T3 Code assistant replies aloud for chosen projects.

Voice watches threads through the read-only T3 CLI (`thread list` / `thread show`), so any
provider (Antigravity, Claude Code, Codex) is covered without per-project hook scripts.
Nothing here ever sends to T3 Code.
"""

import logging
import os
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field

from .t3_integration import CLI


LOGGER = logging.getLogger(__name__)

IN_PROGRESS = frozenset({"pending", "preparing", "queued", "starting", "running"})
LIST_INTERVAL_S = 30.0        # own listing for enabled projects the monitors do not cover
NARRATED_POLL_S = 3.0         # running thread, process narration on
QUIET_POLL_S = 15.0           # running thread, finals only (listings usually report completion sooner)
NARRATION_TTL_S = 30.0        # stale process narration is pointless
FINAL_TTL_S = 600.0
MAX_PENDING = 6
MAX_NARRATIONS_PER_POLL = 2
MAX_FAILURES = 3
SHOW_MESSAGES = 20
MAX_FINISHED = 512


def project_key(path):
    return os.path.normcase(os.path.normpath(path))


def waiting(status):
    return "wait" in status


def speakable(status):
    return status == "completed" or waiting(status)


@dataclass
class _Run:
    project: str
    key: str
    thread_id: str
    run_id: str
    skip_existing: bool = False
    seen: set[str] = field(default_factory=set)
    spoken: set[str] = field(default_factory=set)
    candidate: str = ""
    last_waiting: str = ""
    failures: int = 0
    next_poll: float = 0.0


@dataclass
class _Speech:
    run: _Run
    text: str
    final: bool
    created: float


class T3ReplyWatcher:
    def __init__(self, projects, *, narrate, speak, ready,
                 launcher=None, cli_factory=CLI, clock=time.monotonic, tick=1.0, include_project=False):
        self._projects = projects
        self._narrate = narrate
        self._speak = speak
        self._include_project = include_project
        self._ready = ready
        self._launcher = launcher
        self._cli_factory = cli_factory
        self._clock = clock
        self._tick_s = tick
        self._lock = threading.RLock()
        self._cancel = threading.Event()
        self._wake = threading.Event()
        self._baselined = set()
        self._known = {}
        self._runs = {}
        self._finished = OrderedDict()
        self._listed = {}
        self._pending = deque()
        self._generation = 0
        self._thread = threading.Thread(target=self._loop, name="Voice T3 replies", daemon=True)

    def start(self):
        self._thread.start()

    def close(self):
        self._cancel.set()
        self._wake.set()
        if self._thread.is_alive():
            self._thread.join(timeout=3)

    def clear_pending(self):
        with self._lock:
            self._generation += 1
            self._pending.clear()

    def refresh(self):
        """A direct message just started or steered a turn in a selected project."""
        with self._lock:
            self._listed.clear()
            for run in self._runs.values():
                run.next_poll = 0.0
        self._wake.set()

    def observe(self, project, threads):
        """Feed a thread listing (from Voice's monitors or our own poll)."""
        if not project or threads is None:
            return
        key = project_key(project)
        if key not in self._enabled():
            return
        with self._lock:
            self._ingest(key, project, threads)
        self._wake.set()

    # -- state ---------------------------------------------------------------------------------------

    def _enabled(self):
        enabled = {}
        for path in self._projects() or ():
            if isinstance(path, str) and path:
                enabled.setdefault(project_key(path), path)
        return enabled

    def _finish(self, run_id):
        self._finished[run_id] = None
        self._finished.move_to_end(run_id)
        while len(self._finished) > MAX_FINISHED:
            self._finished.popitem(last=False)

    def _ingest(self, key, project, threads):
        now = self._clock()
        first = key not in self._baselined
        self._baselined.add(key)
        self._listed[key] = now
        for thread in threads:
            run_id = thread.latest_run_id
            # Delegated or agent-created threads are background work, not the user's conversation.
            if not run_id or thread.parent_id or thread.created_by == "agent":
                continue
            state = (key, run_id, thread.status)
            previous = self._known.get(thread.id)
            self._known[thread.id] = state
            if first:
                if thread.status in IN_PROGRESS or waiting(thread.status):
                    self._runs[thread.id] = _Run(project, key, thread.id, run_id,
                                                 skip_existing=True)
                else:
                    self._finish(run_id)
                continue
            if previous == state:
                continue
            tracked = self._runs.get(thread.id)
            if tracked is not None:
                tracked.failures = 0
                tracked.next_poll = 0.0  # the poll settles a superseded run before following the new one
            elif run_id in self._finished:
                continue
            elif thread.status in IN_PROGRESS or speakable(thread.status):
                self._runs[thread.id] = _Run(project, key, thread.id, run_id)
            else:
                self._finish(run_id)  # interrupted, failed or rolled back: nothing to read

    def _forget(self, keys):
        self._baselined &= keys
        self._listed = {key: value for key, value in self._listed.items() if key in keys}
        self._known = {tid: state for tid, state in self._known.items() if state[0] in keys}
        self._runs = {tid: run for tid, run in self._runs.items() if run.key in keys}
        self._pending = deque(item for item in self._pending if item.run.key in keys)

    # -- speech queue --------------------------------------------------------------------------------

    def _queue(self, run, text, final):
        self._pending.append(_Speech(run, text, final, self._clock()))
        while len(self._pending) > MAX_PENDING:
            narration = next((item for item in self._pending if not item.final), None)
            self._pending.remove(narration if narration is not None else self._pending[0])

    def _drain(self):
        with self._lock:
            now = self._clock()
            narrate = self._narrate()
            self._pending = deque(
                item for item in self._pending
                if (item.final or narrate) and now - item.created < (FINAL_TTL_S if item.final else NARRATION_TTL_S)
            )
            if not self._pending:
                return
        if not self._ready():
            return
        with self._lock:
            if not self._pending:
                return
            item = self._pending.popleft()
            generation = self._generation
        try:
            # Pending, expired or evicted narration was never heard. Deduplicate only
            # against the baseline and text actually accepted by desktop playback.
            part = self._unspoken(item.run, item.text)
            if not part:
                return
            if item.run.key not in self._enabled() or self._cancel.is_set():
                return
            if self._include_project:
                result = self._speak(part, item.final, item.run.key)
            else:
                result = self._speak(part, item.final)
            if isinstance(result, dict) and result.get("status") == "queued":
                item.run.spoken.add(item.text)
            elif isinstance(result, dict) and result.get("status") == "busy":
                with self._lock:
                    if generation == self._generation and not self._cancel.is_set():
                        self._pending.appendleft(item)
            LOGGER.info("T3 reply speech (%s): %s", "final" if item.final else "narration",
                        result.get("status") if isinstance(result, dict) else result)
        except Exception:
            LOGGER.exception("T3 reply speech failed")

    # -- polling ---------------------------------------------------------------------------------------

    def _loop(self):
        while not self._cancel.is_set():
            try:
                self._tick()
            except Exception:
                LOGGER.exception("T3 reply watcher tick failed")
            with self._lock:
                busy = bool(self._pending)
            self._wake.wait(0.5 if busy else self._tick_s)
            self._wake.clear()

    def _tick(self):
        if self._cancel.is_set():
            return
        enabled = self._enabled()
        with self._lock:
            self._forget(set(enabled))
        now = self._clock()
        with self._lock:
            stale = [(key, path) for key, path in enabled.items()
                     if now - self._listed.get(key, float("-inf")) >= LIST_INTERVAL_S]
        for key, path in stale:
            if self._cancel.is_set():
                return
            try:
                threads = tuple(self._cli().list(path))
            except (OSError, RuntimeError) as exc:
                LOGGER.debug("T3 reply listing failed (%s)", type(exc).__name__)
                with self._lock:
                    self._listed[key] = self._clock()
                continue
            self.observe(path, threads)
        narrate = bool(self._narrate())
        with self._lock:
            now = self._clock()
            due = [run for run in self._runs.values() if run.next_poll <= now]
        for run in due:
            if self._cancel.is_set():
                return
            self._poll(run, narrate)
        self._drain()

    def _cli(self):
        return self._cli_factory(self._launcher, self._cancel)

    def _poll(self, run, narrate):
        try:
            shown = self._cli().show(run.project, run.thread_id, SHOW_MESSAGES)
            if any(shown["thread"].get(k) not in (None, "", run.thread_id) for k in ("id", "threadId")):
                raise RuntimeError("T3 Code 返回了其他对话。")
        except (OSError, RuntimeError) as exc:
            with self._lock:
                run.failures += 1
                if run.failures >= MAX_FAILURES:
                    LOGGER.warning("Paused polling a T3 thread (%s)", type(exc).__name__)
                    # Preserve spoken prefixes while a live run waits for a new listing state.
                    self._pending = deque(item for item in self._pending if item.run is not run)
                    known = self._known.get(run.thread_id)
                    if known and (known[2] in IN_PROGRESS or waiting(known[2])):
                        run.next_poll = float("inf")
                    elif self._runs.get(run.thread_id) is run:
                        del self._runs[run.thread_id]
                else:
                    run.next_poll = self._clock() + NARRATED_POLL_S
            return
        thread = shown["thread"]
        status = str(thread.get("status") or "")
        latest = str(thread.get("latestRunId") or run.run_id)
        texts = [message["text"] for message in shown["messages"]
                 if isinstance(message, dict) and message.get("role") == "assistant"
                 and message.get("threadId") in (None, "", run.thread_id)
                 and message.get("runId") == run.run_id and isinstance(message.get("text"), str)
                 and message["text"].strip()]
        with self._lock:
            if self._runs.get(run.thread_id) is not run:
                return
            run.failures = 0
            if run.skip_existing:
                # The listing saw a live run. It may have completed before its first show.
                if latest == run.run_id and (status in IN_PROGRESS or waiting(status)):
                    run.spoken.update(texts)
                    run.seen.update(texts)
                    run.candidate = texts[-1] if texts else ""
                run.skip_existing = False
            if latest != run.run_id:
                # A queued follow-up started straight after this run; an interrupted run would
                # normally have been seen as interrupted first.
                self._final(run, texts)
                self._drop(run)
                if latest not in self._finished:
                    follow = _Run(run.project, run.key, run.thread_id, latest)
                    self._runs[run.thread_id] = follow
                return
            if waiting(status):
                # A paused run may resume under the same ID. Keep its prefix and
                # tracking state so its later final is never mistaken for history.
                if texts and texts[-1] != run.last_waiting:
                    if narrate or any(word in status for word in ("approval", "input", "user")):
                        self._final(run, texts)
                    run.last_waiting = texts[-1]
                run.next_poll = self._clock() + QUIET_POLL_S
                return
            if status in IN_PROGRESS:
                run.last_waiting = ""
                if narrate:
                    self._narrate_settled(run, texts)
                run.next_poll = self._clock() + (NARRATED_POLL_S if narrate else QUIET_POLL_S)
                return
            if speakable(status):
                self._final(run, texts)
            else:
                self._pending = deque(item for item in self._pending if item.run is not run)
            self._drop(run)

    def _drop(self, run):
        self._finish(run.run_id)
        if self._runs.get(run.thread_id) is run:
            del self._runs[run.thread_id]

    def _unspoken(self, run, text):
        if text in run.spoken:
            return ""
        prefix = max((spoken for spoken in run.spoken if text.startswith(spoken)), key=len, default="")
        return text[len(prefix):].strip() if prefix else text

    def _narrate_settled(self, run, texts):
        settled = texts[:-1]
        if texts and texts[-1] == run.candidate:
            settled.append(texts[-1])
        run.candidate = texts[-1] if texts else ""
        fresh = []
        for text in settled:
            if text not in run.seen:
                run.seen.add(text)
                fresh.append(text)
        for text in fresh[-MAX_NARRATIONS_PER_POLL:]:
            self._queue(run, text, final=False)

    def _final(self, run, texts):
        """Replace pending narration with one complete final, keeping any spoken prefix."""
        self._pending = deque(item for item in self._pending if item.run is not run)
        if texts and texts[-1] not in run.spoken:
            self._queue(run, texts[-1], final=True)
