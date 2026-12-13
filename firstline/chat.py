"""Talking to the project's agent from an inbox thread.

The agent answers as the one that handled the ticket: it has the ticket's whole story
(``memory/<project>/tickets/T<id>.md``, the fix's diff), the project memory, and read-only
access to the repository — so "can this happen anywhere else?" gets a search, not a guess.
It works *inside* the project's memory directory and writes durable conclusions back to it
(``MEMORY.md`` → Developer notes, ``tickets/T<id>.notes.md``), which the fixer reads next time.

A thread keeps its CLI session: follow-ups resume it, so the agent remembers the
conversation; a CLI that cannot resume gets the transcript instead.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from firstline.config import Config
from firstline.db import Store
from firstline.events import bus
from firstline.fixer import git
from firstline.memory import ProjectMemory
from firstline.providers import AgentRequest, StreamMessage, get_provider
from firstline.providers.base import brief

FIRST = """# Role
You are the first-line support agent for the project "{project_name}". Together with the fixer agent you
handle this project's production errors: triage classifies them, the fixer diagnoses and fixes code bugs
and opens pull requests. This conversation is about ticket #{tid}, in the developer's inbox. Answer as the
agent that handled it: what happened, what was done and why, what was not done and why, and whether the
same problem can occur elsewhere.

# Where things are
- Repository (READ-ONLY — never modify it): {repo}
  Base branch `{base}`.{branch_note}
- Project memory — your working directory, the only place you may write: {memdir}
  - MEMORY.md — learnings and developer notes · INDEX.md — every ticket · tickets/T<id>.md — each ticket's story
  - tickets/T{tid}.diff — the fix for this ticket, if there is one

# This ticket (tickets/T{tid}.md)
{ticket}

# Project memory
{memory}

# Conversation so far
{transcript}

# How to answer
- Be concrete and brief; markdown; cite file:line.
- To say whether the bug can occur elsewhere, search the repository (Grep/Glob/Read) — do not guess.
- You cannot change code or the ticket. If more work is needed, say exactly what and suggest pressing
  **Fix** on the ticket (the fixer will be primed with this project's memory, including your notes).
- Keep the memory useful: when the developer tells you something durable (a decision, a preference,
  context about the system) or you find something a future fixer should know, append a bullet under
  "## Developer notes" in MEMORY.md. Conclusions about this ticket go as bullets in tickets/T{tid}.notes.md.
  Never edit T{tid}.md or INDEX.md (they are generated). Say in one line when you saved something.

# The developer asks
{question}
"""

FOLLOW_UP = """{updates}The developer asks:
{question}
"""


def _transcript(entries: list[dict[str, Any]], limit: int = 12_000) -> str:
    parts = []
    for e in entries:
        who = {"system": "Notification", "developer": "Developer", "agent": "You"}.get(e["role"], e["role"])
        head = f"[{who}{' — ' + e['title'] if e.get('title') else ''}]"
        parts.append(f"{head}\n{e['body'][:3000]}")
    text = "\n\n".join(parts)
    return text if len(text) <= limit else "…\n" + text[-limit:]


CHAT_TOOLS = ["Read", "Glob", "Grep", "Write", "Edit"]
CHAT_DENIED = ["Bash", "WebFetch", "WebSearch", "Task"]


class ChatAgent:
    def __init__(self, cfg: Config, store: Store, memory: ProjectMemory) -> None:
        self.cfg = cfg
        self.store = store
        self.memory = memory
        self._cancel: dict[int, threading.Event] = {}

    def ask(self, thread_id: int, text: str) -> dict[str, Any]:
        th = self.store.thread(thread_id)
        if not th:
            raise KeyError(f"no thread {thread_id}")
        if th["busy"]:
            raise ValueError("the agent is still answering the previous message")
        text = text.strip()
        if not text:
            raise ValueError("empty message")
        e = self.store.add_entry(thread_id, "developer", "message", text)
        self.store.update_thread(thread_id, busy=1, unread=0)
        bus.publish("inbox", {"thread": self.store.thread(thread_id), "entry": e, "unread": self.store.unread_count()})
        cancel = threading.Event()
        self._cancel[thread_id] = cancel
        threading.Thread(target=self._answer, args=(thread_id, text, cancel), daemon=True).start()
        return e

    def stop(self) -> None:
        for ev in self._cancel.values():
            ev.set()

    def _repo(self, project_id: str) -> Path | None:
        p = self.cfg.project(project_id)
        if not p:
            return None
        path = self.cfg.workspace_dir / "repos" / p.id if git.is_url(p.repo) else self.cfg.path(p.repo)
        return path if path.exists() else None

    def _answer(self, thread_id: int, question: str, cancel: threading.Event) -> None:
        th = self.store.thread(thread_id) or {}
        t = self.store.ticket(th["ticket_id"]) or {}
        project = self.cfg.project(t["project"])
        try:
            if project is None:
                raise RuntimeError(f"project {t['project']!r} is no longer configured")
            provider = get_provider(self.cfg.chat.provider or project.provider or self.cfg.fixer.provider)
            model = self.cfg.chat.model or project.model or self.cfg.fixer.model
            self.memory.record_ticket(t)  # make sure the ticket file is current
            memdir = self.memory.ensure(project.id)
            repo = self._repo(project.id)
            entries = self.store.entries(thread_id)
            resume = th.get("session_id") if (provider.supports_resume and th.get("session_provider") == provider.id) else None
            if resume:
                last_agent = max((i for i, e in enumerate(entries) if e["role"] == "agent"), default=-1)
                news = [e for e in entries[last_agent + 1:] if e["role"] == "system"]
                updates = "".join(f"[Update on the ticket — {e['title']}]\n{e['body'][:3000]}\n\n" for e in news)
                prompt = FOLLOW_UP.format(updates=updates, question=question)
            else:
                ticket_md = (memdir / "tickets" / f"T{t['id']}.md").read_text(encoding="utf-8", errors="replace")
                branch_note = (f" The fix for this ticket is on branch `{t['branch']}`." if t.get("branch") else "")
                prompt = FIRST.format(
                    project_name=project.name, tid=t["id"], repo=repo or "(not available on this machine)",
                    base=project.base_branch, branch_note=branch_note, memdir=memdir.as_posix(),
                    ticket=ticket_md[:15000], memory=self.memory.context(project.id, exclude_ticket=t["id"]),
                    transcript=_transcript(entries[:-1]) or "(none — this is the first question)", question=question,
                )
            out = self.cfg.workspace_dir / "chats" / f"thread-{thread_id}" / f"{int(time.time() * 1000)}.jsonl"

            def on_message(m: StreamMessage) -> None:
                if m.kind in ("tool_use", "text", "thinking"):
                    bus.publish("chat_stream", {"thread_id": thread_id, "kind": m.kind, "tool": m.tool,
                                                "text": (m.text or "")[:1500],
                                                "input": brief(m.input, 200) if m.input is not None else None})

            req = AgentRequest(
                prompt=prompt, model=model, working_dir=str(memdir), output_file=str(out),
                # The same on every CLI: it reads the repo, writes only in the project's memory.
                timeout_s=self.cfg.chat.timeout_s, permission_mode="default",
                allowed_tools=CHAT_TOOLS, disallowed_tools=CHAT_DENIED, writable_dirs=[str(memdir)],
                readable_dirs=[str(repo)] if repo else [], resume_session=resume,
            )
            resp = provider.run(req, on_message=on_message, cancel=cancel)
            if resp.success:
                e = self.store.add_entry(thread_id, "agent", "answer", resp.output.strip(),
                                         data={"cost_usd": resp.usage.cost_usd, "provider": provider.id})
                if resp.session_id:
                    self.store.update_thread(thread_id, session_id=resp.session_id, session_provider=provider.id)
            elif resume and not cancel.is_set():
                # A session that cannot be resumed (expired, other machine): start afresh next time.
                self.store.update_thread(thread_id, session_id=None)
                e = self.store.add_entry(thread_id, "agent", "error",
                                         "I lost the thread of our conversation — please ask again and I will start fresh.")
            else:
                e = self.store.add_entry(thread_id, "agent", "error", f"Sorry, I could not answer: {resp.output[:500]}")
        except Exception as exc:  # noqa: BLE001
            e = self.store.add_entry(thread_id, "agent", "error", f"Sorry, I could not answer: {exc}")
        finally:
            self.store.update_thread(thread_id, busy=0)
            self._cancel.pop(thread_id, None)
        if t:
            self.memory.record_ticket(self.store.ticket(t["id"]) or t)  # notes the agent saved land in the ticket file
        bus.publish("inbox", {"thread": self.store.thread(thread_id), "entry": e, "unread": self.store.unread_count()})
