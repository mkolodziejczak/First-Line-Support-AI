"""Getting log lines in: HTTP pushes, tailed files, the demo generator.

Every source feeds lines into an ``Assembler`` per (project, source), which joins
multi-line events — a stack trace is one event, not forty — and hands complete
events to triage. An event is complete when the next one starts or the source
goes quiet for a moment.
"""

from __future__ import annotations

import asyncio
import glob
import os
import re
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from firstline.config import Config, SourceConfig
from firstline.triage.fingerprint import LogEvent
from firstline.triage.rules import packs
from firstline.triage.traces import START

_CONTINUES = re.compile(
    r"^(\s+\S|Traceback \(most recent call last\)|Caused by:|During handling of the above exception|"
    r"The above exception was the direct cause|\.\.\. \d+ more|goroutine \d+ \[)"
)
# A line that opens with its own timestamp or level is a new log record.
_HEADER = re.compile(r"^\s*(\[?\d{4}-\d{2}-\d{2}|\[?\d{2}:\d{2}:\d{2}|\{|(TRACE|DEBUG|INFO|WARN|WARNING|ERROR|FATAL|CRITICAL)\b)")
# A log line that announces a failure the next lines may detail.
_ANNOUNCES = re.compile(r"\b(ERROR|FATAL|CRITICAL|SEVERE|WARN(ING)?|error|exception|failed|failure|panic|crash|unhandled)\b", re.I)
_IDLE_FLUSH_S = 0.6
_MAX_EVENT_LINES = 300

Sink = Callable[[LogEvent], Awaitable[None]]


class Assembler:
    """Joins the lines of one event. Stack traces are recognised by the per-language state
    machines of the rule packs (``triage/rulepacks``), so a Go panic or a Rust backtrace —
    whose lines are not all indented — stays one event, and a trace is attached to the log
    line that announced it (``ERROR checkout failed`` + ``Traceback …``)."""

    def __init__(self, project: str, source: str) -> None:
        self.project = project
        self.source = source
        self._buf: list[str] = []
        self._last = 0.0
        self._machines = packs().machines()
        self._state = {lang: START for lang in self._machines}

    def feed(self, line: str, now: float) -> list[LogEvent]:
        line = line.rstrip("\r\n")
        out: list[LogEvent] = []
        acts = []
        for lang, m in self._machines.items():
            self._state[lang], act = m.step(self._state[lang], line)
            acts.append(act)
        if self._buf and self._continues(line, acts):
            self._buf.append(line)
            if len(self._buf) >= _MAX_EVENT_LINES:
                out += self.flush()
        else:
            out += self.flush()
            if line.strip():
                self._buf = [line]
        self._last = now
        return out

    def _continues(self, line: str, acts: list[str]) -> bool:
        if any(a in ("inside", "end") for a in acts):
            return True
        if "start" in acts:
            # A trace starting right under a log line that announced trouble belongs to it;
            # one that comes with its own timestamp/level, or after unrelated chatter, does not.
            head = self._buf[-1]
            return len(self._buf) == 1 and not _HEADER.match(line) and bool(_ANNOUNCES.search(head))
        return bool(_CONTINUES.match(line))

    def flush(self, now: float | None = None) -> list[LogEvent]:
        if not self._buf:
            return []
        text = "\n".join(self._buf).strip("\n")
        self._buf = []
        return [LogEvent(project=self.project, source=self.source, ts=now or time.time(), text=text)] if text else []

    def idle(self, now: float) -> bool:
        return bool(self._buf) and now - self._last >= _IDLE_FLUSH_S


class Ingest:
    def __init__(self, cfg: Config, sink: Sink) -> None:
        self.cfg = cfg
        self.sink = sink
        self._asm: dict[tuple[str, str], Assembler] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self.sources: list[dict[str, str]] = []

    async def push(self, project: str, source: str, lines: list[str]) -> None:
        now = time.time()
        asm = self._asm.setdefault((project, source), Assembler(project, source))
        for line in lines:
            for line_ in line.split("\n"):
                for ev in asm.feed(line_, now):
                    await self.sink(ev)

    async def _flusher(self) -> None:
        while True:
            await asyncio.sleep(0.25)
            now = time.time()
            for asm in list(self._asm.values()):
                if asm.idle(now):
                    for ev in asm.flush(now):
                        await self.sink(ev)

    def start(self) -> None:
        self._tasks.append(asyncio.create_task(self._flusher()))
        for p in self.cfg.projects:
            for s in p.sources:
                if s.type == "file" and s.path:
                    self._tasks.append(asyncio.create_task(self._tail(p.id, s)))
                    self.sources.append({"project": p.id, "type": "file", "path": s.path})
                elif s.type == "http":
                    self.sources.append({"project": p.id, "type": "http", "path": f"/api/ingest?project={p.id}"})

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _tail(self, project: str, src: SourceConfig) -> None:
        """Follow every file matching ``src.path``; survives rotation and truncation."""
        pattern = str(self.cfg.path(src.path))
        offsets: dict[str, int] = {}
        partial: dict[str, str] = {}
        first = True
        while True:
            for f in sorted(glob.glob(pattern)):
                try:
                    size = os.path.getsize(f)
                except OSError:
                    continue
                if f not in offsets:
                    offsets[f] = 0 if (src.from_start or not first) else size
                if size < offsets[f]:  # truncated or rotated in place
                    offsets[f] = 0
                    partial.pop(f, None)
                if size == offsets[f]:
                    continue
                try:
                    with open(f, "rb") as fh:
                        fh.seek(offsets[f])
                        chunk = fh.read(min(size - offsets[f], 4 << 20))
                except OSError:
                    continue
                offsets[f] += len(chunk)
                text = partial.pop(f, "") + chunk.decode("utf-8", "replace")
                lines = text.split("\n")
                if not text.endswith("\n"):
                    partial[f] = lines.pop()
                name = src.name or Path(f).name
                if lines:
                    await self.push(project, name, lines)
            first = False
            await asyncio.sleep(0.5)
