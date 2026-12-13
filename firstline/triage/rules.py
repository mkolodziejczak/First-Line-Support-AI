"""Tier 1: rules. Free, instant, and trusted only where they cannot be wrong.

In order:

1. the project's own ``ignore_patterns`` / ``error_patterns``;
2. **stack traces** in Java, Python, Go, Rust and Node/TypeScript (``traces.py`` and the YAML
   packs in ``rulepacks/``): a trace logged as an error, whose exception the pack knows to be a
   code bug or an infrastructure problem, is settled here with a title naming the exception
   and the app frame it came from;
3. **language-neutral patterns** (``rulepacks/common.yaml``): out of memory, disk full,
   connection refused, timeouts, DNS, TLS, deprecations, slow requests…;
4. plain DEBUG/INFO chatter with no sign of trouble.

What a rule recognises but cannot settle — a trace whose exception is the app's own
(``PaymentDeclinedError``), a trace logged at WARNING, a segfault — is **ambiguous**: it goes
straight to the judge with the rule's reading attached as a hint. Nothing matched at all goes
on to the local model, then the judge.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from firstline.config import ProjectConfig
from firstline.triage.fingerprint import LogEvent
from firstline.triage.traces import RulePacks, TraceInfo

VERDICTS = ("ok", "warning", "error")

_TROUBLE = re.compile(
    r"\b(exception|traceback|error|errno|failed|failure|panic|panicked|fatal|unhandled|segfault|refused|denied|"
    r"timed? ?out|crash(ed)?|corrupt(ed)?|abort(ed)?|OOM|killed)\b|\b5\d\d\b(?= |$)",
    re.IGNORECASE,
)
_INFRA = re.compile(
    r"ConnectionRefused|ConnectionReset|ECONNREFUSED|ECONNRESET|ETIMEDOUT|TimeoutError|timed out|"
    r"OutOfMemory|MemoryError|No space left|Too many (open files|connections)|getaddrinfo|"
    r"Name or service not known|503 Service Unavailable|502 Bad Gateway|SSL(Error|: )|certificate|"
    r"DiskFull|Read-only file system|Connection pool|could not connect",
    re.IGNORECASE,
)
_PREFIX = re.compile(r"^(<TS>|\[?\d[\d\-:T., +Z]*\]?|\s|\[?(DEBUG|INFO|WARN(ING)?|ERROR|CRITICAL|FATAL)\]?|[-|:])+")


@dataclass
class Decision:
    verdict: str  # ok | warning | error
    tier: str  # rule | model | judge | human | cache | fallback
    confidence: float
    kind: str | None = None  # error only: code | infra
    title: str | None = None
    reason: str | None = None


@dataclass
class Ambiguous:
    """A rule recognised the event but cannot settle it: ask the judge, with this hint."""

    hint: str
    suggested: Decision  # what the rules would say if no judge answers


def guess_kind(event: LogEvent) -> str:
    return "infra" if _INFRA.search(event.text) else "code"


def guess_title(event: LogEvent) -> str:
    exc = event.exception()
    if exc:
        return exc[:140]
    head = _PREFIX.sub("", event.first_line).strip()
    return (head or event.first_line)[:140]


_packs: RulePacks | None = None


def load_packs(extra: list[Path] | None = None) -> RulePacks:
    """(Re)load the rule packs: built-ins plus any extra files or directories."""
    global _packs  # noqa: PLW0603
    _packs = RulePacks(extra)
    return _packs


def packs() -> RulePacks:
    return _packs or load_packs()


class Rules:
    def __init__(self, project: ProjectConfig | None) -> None:
        self.ignore = [re.compile(p) for p in (project.ignore_patterns if project else [])]
        self.errors = [re.compile(p) for p in (project.error_patterns if project else [])]

    def decide(self, event: LogEvent) -> Decision | Ambiguous | None:
        text = event.text
        if any(p.search(text) for p in self.ignore):
            return Decision("ok", "rule", 1.0, reason="matches the project's ignore_patterns")
        if any(p.search(text) for p in self.errors):
            return Decision("error", "rule", 1.0, kind=guess_kind(event), title=guess_title(event),
                            reason="matches the project's error_patterns")

        trace = packs().analyze(text)
        if trace:
            return self._trace(event, trace)

        hit = packs().match_common(text, event.level)
        if hit:
            reason = f"common pattern '{hit['id']}'"
            if hit["verdict"] == "error":
                d = Decision("error", "rule", 0.9, kind=hit.get("kind"), title=guess_title(event), reason=reason)
                if not d.kind:
                    d.kind = guess_kind(event)
                    return Ambiguous(f"rule: {reason} says error; code or infra is unclear", d)
                return d
            return Decision(hit["verdict"], "rule", 0.9, reason=reason)

        if event.level in ("debug", "info") and not _TROUBLE.search(text):
            return Decision("ok", "rule", 0.97, reason=f"{event.level.upper()} line with no sign of trouble")
        if event.level is None and not _TROUBLE.search(text):
            return Decision("ok", "rule", 0.9, reason="no level and no sign of trouble")
        return None

    def _trace(self, event: LogEvent, t: TraceInfo) -> Decision | Ambiguous:
        title = t.title()
        reason = f"{t.language} trace: {t.type or 'exception'}" + (f" — {t.kind_reason}" if t.kind_reason else "")
        settled = event.level in ("error", "critical", None)
        d = Decision("error", "rule", 0.95, kind=t.kind or guess_kind(event), title=title, reason=reason)
        if not settled:
            # A trace logged at INFO/WARNING was caught and handled — maybe fine, maybe not.
            return Ambiguous(f"rule: {t.hint()}; the trace was logged at {event.level}, so it may be handled",
                             Decision("warning", "rule", 0.6, title=title, reason=reason))
        if t.kind is None:
            return Ambiguous(f"rule: {t.hint()}; the exception type is not in the {t.language} pack", d)
        return d

    def prior(self, event: LogEvent) -> Decision:
        if event.level in ("error", "critical") or event.has_trace:
            return Decision("error", "fallback", 0.6, kind=guess_kind(event), title=guess_title(event),
                            reason="error level or stack trace (no judge decision)")
        if event.level == "warning":
            return Decision("warning", "fallback", 0.6, reason="warning level (no judge decision)")
        if _TROUBLE.search(event.text):
            return Decision("warning", "fallback", 0.5, reason="trouble words without an error level")
        return Decision("ok", "fallback", 0.6)
