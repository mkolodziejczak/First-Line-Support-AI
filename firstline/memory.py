"""Project memory: what the agents of a project know, have done and have been told.

One directory per project (``workspace/memory/<project>/``), plain markdown so a
developer can read and edit it too:

- ``MEMORY.md`` — durable knowledge: *Learnings* the fixer records after each fix
  ("digital orders have no shipping address; code touching shipping must handle None")
  and *Developer notes* the chat agent records from conversations.
- ``INDEX.md`` — every ticket the project has had, one line each, newest first.
- ``tickets/T<id>.md`` — one ticket's whole story: the error, how triage classified it and
  why, the diagnosis, the fix and its report, the PR, its timeline, and notes from
  conversations about it. ``tickets/T<id>.diff`` holds the fix itself.

The fixer is primed with ``MEMORY.md`` and the index, so it knows what was fixed before and
where; the chat agent works inside this directory and keeps it up to date.
"""

from __future__ import annotations

import json
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from firstline.config import Config
from firstline.db import Store

_TEMPLATE = """# Project memory — {name}

What the support agents of this project know. The fixer reads this before every fix; the
inbox agent reads it before answering and adds to it. Edit freely.

## Learnings
<!-- Durable facts about the codebase, added by the fixer after each fix. -->

## Developer notes
<!-- Decisions, preferences and context from conversations with developers. -->
"""

_lock = threading.Lock()


def _norm(s: str) -> str:
    return re.sub(r"\W+", " ", s.lower()).strip()


class ProjectMemory:
    def __init__(self, cfg: Config, store: Store) -> None:
        self.cfg = cfg
        self.store = store

    def dir(self, project: str) -> Path:
        return self.cfg.workspace_dir / "memory" / project

    def ensure(self, project: str) -> Path:
        d = self.dir(project)
        (d / "tickets").mkdir(parents=True, exist_ok=True)
        mem = d / "MEMORY.md"
        if not mem.exists():
            p = self.cfg.project(project)
            mem.write_text(_TEMPLATE.format(name=p.name if p else project), encoding="utf-8")
        return d

    # -- writing ----------------------------------------------------------------------

    def add_learnings(self, project: str, ticket_id: int, learnings: list[str], section: str = "Learnings") -> int:
        """Append new bullet points under a section of MEMORY.md, skipping ones already there."""
        items = [x.strip().lstrip("-• ").strip() for x in learnings if x and x.strip()]
        if not items:
            return 0
        d = self.ensure(project)
        with _lock:
            mem = d / "MEMORY.md"
            text = mem.read_text(encoding="utf-8")
            have = {_norm(re.sub(r"\(#\d+\)\s*$", "", ln[2:])) for ln in text.splitlines() if ln.startswith("- ")}
            new = [f"- {x} (#{ticket_id})" for x in items if _norm(x) not in have]
            if not new:
                return 0
            head = f"## {section}"
            if head not in text:
                text = text.rstrip() + f"\n\n{head}\n"
            # Insert at the end of the section (before the next heading).
            start = text.index(head)
            nxt = text.find("\n## ", start + len(head))
            end = len(text) if nxt == -1 else nxt
            block = text[start:end].rstrip() + "\n" + "\n".join(new) + "\n"
            text = text[:start] + block + ("\n" + text[end:].lstrip("\n") if nxt != -1 else "")
            mem.write_text(text, encoding="utf-8")
            return len(new)

    def record_ticket(self, ticket: dict[str, Any]) -> None:
        """(Re)write a ticket's file and the project index from the board's current state."""
        project, tid = ticket["project"], ticket["id"]
        d = self.ensure(project)
        result = ticket.get("result") if isinstance(ticket.get("result"), dict) else {}
        events = self.store.ticket_events(tid)
        notes_file = d / "tickets" / f"T{tid}.notes.md"
        when = lambda ts: time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))  # noqa: E731

        lines = [
            f"# T{tid} — {ticket['title']}", "",
            f"- **Status:** {ticket['status']} · **kind:** {ticket['kind']} · **severity:** {ticket['severity']}",
            f"- **Seen:** {ticket['occurrences']}× · first {when(ticket['first_seen'])} · last {when(ticket['last_seen'])}",
            f"- **Triage:** {ticket.get('reason') or '-'}",
        ]
        if ticket.get("recurrence_of"):
            lines.append(f"- **Recurrence of:** T{ticket['recurrence_of']}")
        if ticket.get("pr_url"):
            lines.append(f"- **Pull request:** {ticket['pr_url']}")
        if ticket.get("branch"):
            lines.append(f"- **Branch:** `{ticket['branch']}`")
        if result:
            for k, label in (("status", "Fixer outcome"), ("root_cause", "Root cause"), ("summary", "Summary"),
                             ("tests", "Tests"), ("files_changed", "Files changed")):
                if result.get(k):
                    v = ", ".join(result[k]) if isinstance(result[k], list) else result[k]
                    lines.append(f"- **{label}:** {v}")
            if result.get("related_risks"):
                lines.append(f"- **Related risks noted by the fixer:** {result['related_risks']}")
        lines += ["", "## The error as logged", "```", ticket["sample"][:6000], "```"]
        if ticket.get("report"):
            lines += ["", "## Fixer report", "", ticket["report"].strip()]
        run_dir = result.get("run_dir") if result else None
        if run_dir and (Path(run_dir) / "diff.patch").exists():
            shutil.copyfile(Path(run_dir) / "diff.patch", d / "tickets" / f"T{tid}.diff")
            lines += ["", f"The fix itself: `tickets/T{tid}.diff`."]
        lines += ["", "## Timeline"] + [f"- {when(e['ts'])} — {e['text']}" for e in events[-40:]]
        if notes_file.exists():
            lines += ["", "## Notes from conversations", "", notes_file.read_text(encoding="utf-8").strip()]
        (d / "tickets" / f"T{tid}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        self._index(project)

    def _index(self, project: str) -> None:
        rows = [t for t in self.store.tickets() if t["project"] == project]
        out = [f"# Ticket index — {project}", "", "Newest first. Details in `tickets/T<id>.md`.", ""]
        for t in rows:
            r = t.get("result") if isinstance(t.get("result"), dict) else {}
            extra = f" — {r['summary']}" if r.get("summary") else (f" — {t['reason']}" if t.get("reason") else "")
            out.append(f"- T{t['id']} [{t['status']}, {t['kind']}, ×{t['occurrences']}] {t['title']}{extra}"[:400])
        (self.dir(project) / "INDEX.md").write_text("\n".join(out) + "\n", encoding="utf-8")

    def note_on_ticket(self, project: str, ticket_id: int, text: str) -> None:
        d = self.ensure(project)
        with (d / "tickets" / f"T{ticket_id}.notes.md").open("a", encoding="utf-8") as fh:
            fh.write(f"- {time.strftime('%Y-%m-%d %H:%M')} — {text.strip()}\n")

    def on_ticket(self, t: dict[str, Any], status: str, note: str | None) -> None:
        """Board hook: keep the ticket's file and the index current; bank the fixer's learnings."""
        if status in ("review", "needs_human", "no_fix"):
            self.add_learnings(t["project"], t["id"], learnings_of(t.get("result")))
        self.record_ticket(t)

    # -- reading ---------------------------------------------------------------------

    def context(self, project: str, max_chars: int = 8000, exclude_ticket: int | None = None) -> str:
        """MEMORY.md plus the most recent index lines, for an agent's prompt."""
        d = self.ensure(project)
        mem = (d / "MEMORY.md").read_text(encoding="utf-8")
        idx = (d / "INDEX.md").read_text(encoding="utf-8") if (d / "INDEX.md").exists() else ""
        idx_lines = [ln for ln in idx.splitlines() if ln.startswith("- T")
                     and not (exclude_ticket and ln.startswith(f"- T{exclude_ticket} "))][:40]
        text = mem.strip() + ("\n\n## Earlier tickets (newest first)\n" + "\n".join(idx_lines) if idx_lines else "")
        return text if len(text) <= max_chars else text[:max_chars] + "\n… (truncated — read MEMORY.md for the rest)"

    def files(self, project: str) -> dict[str, str]:
        d = self.ensure(project)
        out = {"MEMORY.md": (d / "MEMORY.md").read_text(encoding="utf-8")}
        if (d / "INDEX.md").exists():
            out["INDEX.md"] = (d / "INDEX.md").read_text(encoding="utf-8")
        return out


def learnings_of(result: Any) -> list[str]:
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except json.JSONDecodeError:
            return []
    if not isinstance(result, dict):
        return []
    v = result.get("learnings") or []
    return [str(x) for x in v] if isinstance(v, list) else [str(v)]
