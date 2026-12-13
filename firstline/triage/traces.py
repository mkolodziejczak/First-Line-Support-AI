"""Language-aware rule packs: stack-trace detection, exception extraction, code/infra calls.

Each YAML file in ``rulepacks/`` describes one language:

- ``trace``: a line-by-line state machine that recognises that language's stack traces
  (``[from_state(s), regex, to_state]``; ``start`` is idle, an unmatched line resets to it).
  The Java, Python and Go machines are ported from Google's fluent-plugin-detect-exceptions
  (Apache 2.0); Rust and Node are added here. The same machines drive multi-line assembly in
  ``ingest.py``, so a Go panic or a Rust backtrace (whose lines are not all indented) arrives
  as one event.
- ``exception`` / ``frames``: how to read the exception type and message, and the frames,
  from an assembled event; ``library_frames`` tell framework frames from the app's own.
- ``kinds``: exception types and message fragments that make an error a ``code`` bug (send
  to the fixer) or an ``infra`` problem (network, memory, disk, upstream).

``common.yaml`` holds language-neutral message patterns for events with no trace.

Extra packs (``triage.rule_packs`` in the config) load after the built-ins; a pack for a
language that already exists adds to it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

BUILTIN_DIR = Path(__file__).parent / "rulepacks"
START = "start"


@dataclass
class Machine:
    rules: list[tuple[frozenset[str], re.Pattern[str], str]] = field(default_factory=list)

    def step(self, state: str, line: str) -> tuple[str, str]:
        """(next state, action) with action in none | start | inside | end."""
        for frm, rx, to in self.rules:
            if state in frm and rx.search(line):
                if state == START:
                    return to, ("start" if to != START else "none")
                return to, ("end" if to == START else "inside")
        if state != START:  # the trace is over; this line may start the next one
            nxt, act = self.step(START, line)
            return nxt, (act if act == "start" else "none")
        return START, "none"


@dataclass
class Pack:
    language: str
    machine: Machine | None = None
    trace_from: str | None = None
    exception_pick: str = "last"
    exceptions: list[tuple[re.Pattern[str], str | None]] = field(default_factory=list)
    frames_pick: str = "first"
    frames_after_exception: bool = False
    frames: list[re.Pattern[str]] = field(default_factory=list)
    library: list[re.Pattern[str]] = field(default_factory=list)
    kind_types: dict[str, list[re.Pattern[str]]] = field(default_factory=lambda: {"infra": [], "code": []})
    kind_messages: dict[str, list[re.Pattern[str]]] = field(default_factory=lambda: {"infra": [], "code": []})
    patterns: list[dict[str, Any]] = field(default_factory=list)  # common.yaml


@dataclass
class TraceInfo:
    language: str
    type: str | None
    message: str | None
    file: str | None = None
    line: int | None = None
    func: str | None = None
    kind: str | None = None
    kind_reason: str | None = None
    frames: int = 0
    # The app's own frames, innermost first: (file, func). Grouping uses these.
    app_frames: list[tuple[str, str]] = field(default_factory=list)

    def where(self) -> str:
        if not self.file:
            return ""
        parts = re.split(r"[/\\]", self.file)
        short = "/".join(parts[-2:])
        loc = f"{short}:{self.line}" if self.line else short
        # com.example.orders.PricingService.total → PricingService.total; main.(*Server).handle → (*Server).handle
        func = ".".join(self.func.split(".")[-2:]) if self.func and self.func.count(".") >= 2 else (self.func or "")
        return f"{func} ({loc})".strip()

    def title(self) -> str:
        head = (self.type or "error").split(".")[-1]  # shop.payments.GatewayTimeout → GatewayTimeout
        where = self.where()
        msg = (self.message or "").strip()
        t = f"{head} in {where}" if where else head
        if msg:
            t += f": {msg}"
        return t[:140]

    def hint(self) -> str:
        bits = [f"language={self.language}", f"exception={self.type}"]
        if self.message:
            bits.append(f"message={self.message[:200]}")
        if self.file:
            bits.append(f"app frame={self.where()}")
        bits.append(f"kind={self.kind or 'unknown'}" + (f" ({self.kind_reason})" if self.kind_reason else ""))
        return "; ".join(bits)


def _rx(p: str, flags: int = 0) -> re.Pattern[str]:
    return re.compile(p, flags)


class RulePacks:
    def __init__(self, extra: list[Path] | None = None) -> None:
        self.packs: dict[str, Pack] = {}
        files = sorted(BUILTIN_DIR.glob("*.yaml"))
        for p in extra or []:
            files += sorted(p.glob("*.yaml")) if p.is_dir() else [p]
        for f in files:
            self._load(yaml.safe_load(f.read_text(encoding="utf-8")) or {}, f)
        for pack in self.packs.values():  # node reuses java's "at …" machine, plus its own rules
            if pack.trace_from and pack.trace_from in self.packs:
                base = self.packs[pack.trace_from].machine
                if base:
                    pack.machine = Machine(base.rules + (pack.machine.rules if pack.machine else []))

    def _load(self, d: dict[str, Any], src: Path) -> None:
        lang = d.get("language")
        if not lang:
            raise ValueError(f"{src}: rule pack needs a 'language'")
        pack = self.packs.setdefault(lang, Pack(lang))
        if d.get("trace"):
            pack.machine = pack.machine or Machine()
            for frm, rx, to in d["trace"]:
                states = frozenset([frm] if isinstance(frm, str) else frm)
                pack.machine.rules.append((states, _rx(rx), to))
        pack.trace_from = d.get("trace_from", pack.trace_from)
        exc = d.get("exception") or {}
        pack.exception_pick = exc.get("pick", pack.exception_pick)
        for e in exc.get("patterns") or []:
            pat, typ = (e["pattern"], e.get("type")) if isinstance(e, dict) else (e, None)
            pack.exceptions.append((_rx(pat, re.M), typ))
        fr = d.get("frames") or {}
        pack.frames_pick = fr.get("pick", pack.frames_pick)
        pack.frames_after_exception = fr.get("after_exception", pack.frames_after_exception)
        pack.frames += [_rx(p, re.M) for p in fr.get("patterns") or []]
        pack.library += [_rx(p) for p in d.get("library_frames") or []]
        for kind, spec in (d.get("kinds") or {}).items():
            pack.kind_types.setdefault(kind, []).extend(_rx(f"(?:{t})") for t in spec.get("types") or [])
            pack.kind_messages.setdefault(kind, []).extend(_rx(m, re.I) for m in spec.get("messages") or [])
        for p in d.get("patterns") or []:
            pack.patterns.append({**p, "rx": _rx(p["match"], re.I if p.get("ignore_case", True) else 0)})

    # -- streaming: which lines belong to a trace (used by the assembler) --------------------

    def machines(self) -> dict[str, Machine]:
        return {k: p.machine for k, p in self.packs.items() if p.machine}

    # -- whole events ------------------------------------------------------------------------

    def analyze(self, text: str) -> TraceInfo | None:
        """Recognise a stack trace in an assembled event and read it. None = no trace."""
        lines = text.split("\n")
        best: tuple[int, int, str] | None = None
        for lang, m in self.machines().items():
            state, started, inside = START, False, 0
            for line in lines:
                state, act = m.step(state, line)
                started |= act == "start"
                inside += act in ("inside", "end")
            if not started or inside == 0:
                continue
            pack = self.packs[lang]
            frames = sum(len(rx.findall(text)) for rx in pack.frames)
            score = (frames, inside, lang)
            if best is None or score[:2] > best[:2]:
                best = score
        if best is None:
            return None
        return self._read(self.packs[best[2]], text, best[0])

    def _read(self, pack: Pack, text: str, nframes: int) -> TraceInfo:
        found: list[tuple[int, str | None, str | None]] = []
        for rx, typ in pack.exceptions:
            for m in rx.finditer(text):
                g = m.groupdict()
                found.append((m.start(), g.get("type") or typ, (g.get("message") or "").strip() or None))
        found.sort(key=lambda x: x[0])
        exc = (found[-1] if pack.exception_pick == "last" else found[0]) if found else (0, None, None)
        info = TraceInfo(pack.language, exc[1], exc[2], frames=nframes)

        frames: list[tuple[int, dict[str, str | None]]] = []
        for rx in pack.frames:
            frames += [(m.start(), m.groupdict()) for m in rx.finditer(text)]
        frames.sort(key=lambda x: x[0])
        if pack.frames_after_exception and found:
            after = [f for f in frames if f[0] > exc[0]]
            frames = after or frames
        app = [f for f in frames if not any(lib.search(f[1].get("func") or "") or lib.search(f[1].get("file") or "")
                                            for lib in pack.library)]
        pool = app or frames
        inner_first = pool[::-1] if pack.frames_pick == "last" else pool
        info.app_frames = [(f[1].get("file") or "", f[1].get("func") or "") for f in inner_first]
        if pool:
            g = (pool[-1] if pack.frames_pick == "last" else pool[0])[1]
            info.file, info.func = g.get("file"), g.get("func")
            line = g.get("line")
            info.line = int(line) if line else None

        info.kind, info.kind_reason = self._kind(pack, info, text)
        return info

    @staticmethod
    def _kind(pack: Pack, info: TraceInfo, text: str) -> tuple[str | None, str | None]:
        short = (info.type or "").split(".")[-1]
        for kind in ("infra", "code"):
            for rx in pack.kind_types.get(kind, []):
                if info.type and (rx.fullmatch(short) or rx.fullmatch(info.type)):
                    return kind, f"{short} is a known {kind} exception in {pack.language}"
        haystack = f"{info.message or ''}\n{text}"
        for kind in ("infra", "code"):
            for rx in pack.kind_messages.get(kind, []):
                if rx.search(haystack):
                    return kind, f"message matches {kind} pattern /{rx.pattern}/"
        return None, None

    def match_common(self, text: str, level: str | None) -> dict[str, Any] | None:
        common = self.packs.get("common")
        for p in common.patterns if common else []:
            if "levels" in p and level not in p["levels"]:
                continue
            if p["rx"].search(text):
                return p
        return None
