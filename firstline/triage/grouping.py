"""Which tickets an error belongs to: a deterministic signature, and a judge for the doubtful case.

**Signature** (decides almost everything, free). Two errors are the same issue when the same
exception type is raised from the same function of the app's own code (the innermost app
frame, by file and function, *without line numbers*). So:

- a deploy that shifts lines, a different message (ids, amounts), or a change in how the trace
  was logged does not split one bug into two tickets;
- the same faulty line reached through another caller is the same issue (the ticket keeps the
  frames of its first occurrence for context);
- a *different* exception in the same function is a different issue.

Errors without a stack trace fall back to their masked template.

**Near-duplicates** (rare, asks the judge): the same exception type raised from *different*
functions may share an upstream root cause (``shipping_address`` is None for digital orders,
so two shipping functions crash) — or be two unrelated bugs. Code cannot tell; that closed
yes/no question with a probability goes to the judge, once per new signature.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field
from typing import Any

from firstline.triage.fingerprint import template
from firstline.triage.rules import packs

_FRAMES = 3  # kept for context; only the innermost one is part of the key
VERSION = 2  # bump when the key changes: tickets are re-keyed at startup
_PREFIX = re.compile(r"^(<TS>|<N>|[\s\[\]|:,-]|(TRACE|DEBUG|INFO|WARN(ING)?|ERROR|CRITICAL|FATAL)\b)+")


@dataclass
class Signature:
    key: str  # short hash, what tickets are grouped by
    kind: str  # trace | template
    language: str | None = None
    exception: str | None = None  # short type name
    frames: list[str] = field(default_factory=list)  # "file.py:func", innermost first
    text: str = ""  # human-readable form of what was hashed
    message: str | None = None  # the exception message (masked), for the judge
    version: int = VERSION

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


def _frame(file: str, func: str) -> str:
    base = re.split(r"[/\\]", file)[-1] if file else ""
    return f"{base}:{func}" if func else base


def signature(project: str, text: str) -> Signature:
    t = packs().analyze(text)
    if t and (t.type or t.app_frames):
        exc = (t.type or "").split(".")[-1] or None
        frames = [_frame(f, fn) for f, fn in t.app_frames[:_FRAMES]]
        parts = [t.language, exc or "?", *frames[:1]]
        if not frames:  # a panic with no backtrace: its message is all there is
            parts.append(template(t.message or ""))
        readable = " | ".join(p for p in parts if p)
        sig = Signature("", "trace", t.language, exc, frames, readable, template(t.message or "")[:300] or None)
    else:
        first = template(text).split("\n", 1)[0]
        readable = _PREFIX.sub("", first).strip() or first
        sig = Signature("", "template", text=readable)
    sig.key = hashlib.sha1(f"{project}\n{sig.text}".encode("utf-8", "replace")).hexdigest()[:16]
    return sig


def near(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Could two different signatures still be one issue? Only when the same exception type
    comes from different functions — the one case code cannot settle. (Same type, same
    function: identical keys, already one group. Different type: different issue.)"""
    if a.get("kind") != "trace" or b.get("kind") != "trace" or a.get("key") == b.get("key"):
        return False
    if a.get("language") != b.get("language") or not a.get("exception") or a.get("exception") != b.get("exception"):
        return False
    fa, fb = a.get("frames") or [], b.get("frames") or []
    return bool(fa and fb) and fa[0] != fb[0]
