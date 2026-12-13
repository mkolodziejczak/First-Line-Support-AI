"""Turning a raw log event into (level, template, fingerprint).

The template is the event with everything that varies between occurrences masked
out — timestamps, ids, numbers, addresses — so ten thousand copies of one stack
trace share one fingerprint and cost one decision. Masking is deliberately
conservative about words: exception names, function names and dictionary keys
(``KeyError: 'shipping_address'``) are what tell two errors apart, so they stay.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field

LEVELS = {
    "trace": "debug", "debug": "debug", "fine": "debug", "verbose": "debug",
    "info": "info", "information": "info", "notice": "info",
    "warn": "warning", "warning": "warning",
    "error": "error", "err": "error", "severe": "error",
    "fatal": "critical", "critical": "critical", "crit": "critical", "panic": "critical", "emerg": "critical",
    "alert": "critical",
}

_LEVEL_RE = re.compile(
    r"(?<![\w-])(TRACE|DEBUG|FINE|VERBOSE|INFO|INFORMATION|NOTICE|WARN|WARNING|ERROR|ERR|SEVERE|FATAL|CRITICAL|CRIT|PANIC|EMERG|ALERT)(?![\w-])"
)

_MASKS: list[tuple[re.Pattern[str], str]] = [
    # ISO-ish and common log timestamps.
    (re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?"), "<TS>"),
    (re.compile(r"\b\d{2}/\w{3}/\d{4}:\d{2}:\d{2}:\d{2}(?: [+-]\d{4})?"), "<TS>"),
    (re.compile(r"\b\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\b"), "<TS>"),
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"), "<UUID>"),
    (re.compile(r"\b0x[0-9a-fA-F]+\b"), "<HEX>"),
    (re.compile(r"\b[0-9a-fA-F]{12,}\b"), "<HEX>"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "<EMAIL>"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b"), "<IP>"),
    (re.compile(r"https?://[^\s\"']+"), "<URL>"),
    # Long quoted values are payloads; short ones are usually keys or names worth keeping.
    (re.compile(r"'[^'\n]{40,}'|\"[^\"\n]{40,}\""), "<STR>"),
    (re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?![\w.])"), "<N>"),
]

_TRACE_START = re.compile(
    r"Traceback \(most recent call last\)|^\s+at [\w$.<>]+\(|^Caused by:|^\s*File \".*\", line \d+|"
    r"^goroutine \d+ \[|^panic: |^\s+\.\.\. \d+ more|Exception in thread"
)
_EXC_LINE = re.compile(r"^\s*(?:[\w.]+\.)?(\w*(?:Error|Exception|Exit|Interrupt|Warning|Fault))\b[:(]?(.*)$")


@dataclass
class LogEvent:
    project: str
    source: str
    ts: float
    text: str
    level: str | None = None  # normalised: debug | info | warning | error | critical
    meta: dict[str, object] = field(default_factory=dict)

    @property
    def first_line(self) -> str:
        return self.text.split("\n", 1)[0]

    @property
    def has_trace(self) -> bool:
        return any(_TRACE_START.search(line) for line in self.text.splitlines())

    def exception(self) -> str | None:
        """The last exception line (``KeyError: 'shipping_address'``), if any."""
        for line in reversed(self.text.splitlines()):
            m = _EXC_LINE.match(line)
            if m and m.group(1):
                return line.strip()
        return None


def parse_level(text: str) -> str | None:
    head = text.split("\n", 1)[0][:300]
    m = _LEVEL_RE.search(head)
    return LEVELS.get(m.group(1).lower()) if m else None


def from_json(line: str) -> tuple[str, str | None] | None:
    """A JSON log line → (readable text, level). None if it is not JSON."""
    s = line.strip()
    if not (s.startswith("{") and s.endswith("}")):
        return None
    try:
        d = json.loads(s)
    except json.JSONDecodeError:
        return None
    if not isinstance(d, dict):
        return None
    lvl = d.get("level") or d.get("severity") or d.get("lvl") or d.get("log.level") or d.get("levelname")
    msg = d.get("message") or d.get("msg") or d.get("event") or ""
    parts = [f"{str(lvl).upper()} {msg}" if lvl else str(msg)]
    for k in ("logger", "service", "path", "route", "status"):
        if k in d:
            parts[0] += f" {k}={d[k]}"
    for k in ("exception", "exc_info", "stack", "stack_trace", "stacktrace", "error", "err"):
        v = d.get(k)
        if isinstance(v, dict):
            v = "\n".join(str(x) for x in v.values())
        if v:
            parts.append(str(v))
    level = LEVELS.get(str(lvl).lower()) if lvl else None
    return "\n".join(parts), level


def template(text: str) -> str:
    lines = []
    for raw in text.splitlines()[:60]:  # long traces: the top tells them apart
        t = raw.rstrip()
        for pat, rep in _MASKS:
            t = pat.sub(rep, t)
        t = re.sub(r"\s+", " ", t).strip()
        if t:
            lines.append(t)
    return "\n".join(lines)


def fingerprint(project: str, tmpl: str) -> str:
    return hashlib.sha1(f"{project}\n{tmpl}".encode("utf-8", "replace")).hexdigest()[:16]
