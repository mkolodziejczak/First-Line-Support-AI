"""The developer's inbox: one thread per ticket, written to when there is something to know.

- **Fix ready** — the report, the root cause, the tests, and the PR (or branch) to review.
- **Needs your attention** — the fixer could not fix it, or found it is not a bug; why.
- **Not being fixed** — an error that was deliberately not sent to the fixer (a third-party
  timeout, a full disk…) and the reason it was classified that way.
- **New error** — a code error in a project with auto-fix off.
- **Came back** — an error that recurred after its ticket was closed.
- **PR merged** — recorded on the thread without marking it unread.

Each thread is also a conversation with the project's agent (``chat.py``).
"""

from __future__ import annotations

from typing import Any

from firstline.config import Config
from firstline.db import Store
from firstline.events import bus


def _result(t: dict[str, Any]) -> dict[str, Any]:
    return t["result"] if isinstance(t.get("result"), dict) else {}


class Inbox:
    def __init__(self, cfg: Config, store: Store) -> None:
        self.cfg = cfg
        self.store = store

    def post(self, ticket: dict[str, Any], kind: str, title: str, body: str, *, data: Any = None,
             notify: bool = True) -> dict[str, Any]:
        tid = self.store.ensure_thread(ticket["id"], ticket["project"], ticket["title"], kind)
        e = self.store.add_entry(tid, "system", kind, body, title=title, data=data, notify=notify)
        bus.publish("inbox", {"thread": self.store.thread(tid), "entry": e, "unread": self.store.unread_count()})
        return e

    # -- from the board -----------------------------------------------------------------

    def on_ticket(self, t: dict[str, Any], status: str, note: str | None) -> None:
        project = self.cfg.project(t["project"])
        auto = bool(project and self.cfg.auto_fix(project))
        if status == "created":
            if t.get("recurrence_of"):
                self.post(t, "recurrence", f"↺ Came back after #{t['recurrence_of']} was closed",
                          self._error_block(t) + f"\n\nThe same error was fixed or closed as #{t['recurrence_of']} and is "
                          "occurring again — the fix may not have been deployed, or did not cover every path. "
                          + ("A new fix attempt is queued." if auto and t["kind"] == "code" else ""))
            elif t["kind"] == "infra" and not (auto and self.cfg.fixer.investigate_infra):
                self.post(t, "not_fixing", "Not being fixed — looks environmental", self._not_fixing(t))
            elif not auto:
                self.post(t, "new_error", "New error (auto-fix is off for this project)",
                          self._error_block(t) + "\n\nPress **Fix** on the ticket to send it to the fixer, or ask me about it here.")
        elif status == "review":
            self.post(t, "fix_ready", "Fix ready for review", self._fix_ready(t), data={"pr_url": t.get("pr_url")})
        elif status == "needs_human":
            self.post(t, "needs_human", "Needs your attention", self._needs_human(t, note))
        elif status == "no_fix":
            self.post(t, "not_fixing", "Not being fixed — the agent checked the code", self._no_fix(t))
        elif status == "merged":
            # The duplicate's thread (if it had one) is archived; the surviving ticket's thread notes it.
            own = self.store.thread_for_ticket(t["id"])
            if own:
                self.store.update_thread(own["id"], archived=1, unread=0)
            into = self.store.ticket(t["duplicate_of"]) if t.get("duplicate_of") else None
            if into and self.store.thread_for_ticket(into["id"]):
                self.post(into, "grouped", f"#{t['id']} merged into this ticket",
                          f"`{t['title']}` turned out to be the same issue: {note or ''}", notify=False)
            else:
                bus.publish("inbox", {"thread": None, "entry": None, "unread": self.store.unread_count()})
        elif status == "done" and note and "merged" in note.lower():
            self.post(t, "merged", "PR merged", "The pull request was merged. Thanks for reviewing!", notify=False)

    # -- message bodies -----------------------------------------------------------------

    def _error_block(self, t: dict[str, Any]) -> str:
        first = t["sample"].strip().splitlines()
        tail = "\n".join(first[-6:]) if len(first) > 6 else "\n".join(first)
        return (f"**#{t['id']} · {t['project']}** — `{t['title']}`  \n"
                f"Seen {t['occurrences']}×.\n\n```\n{tail[:1500]}\n```")

    def _not_fixing(self, t: dict[str, Any]) -> str:
        return (
            self._error_block(t)
            + "\n\n**Why no fix was attempted:** this error was classified as an *infrastructure / environment* "
            "problem — something outside the code (a third-party service, the network, memory, disk, credentials), "
            "which a code change is unlikely to solve.\n\n"
            f"**Classifier's reasoning:** {t.get('reason') or '—'}\n\n"
            "If you think the code should handle this better (a retry, a timeout, a fallback, a clearer error), "
            "press **Fix** on the ticket, or ask me here what could be done."
        )

    def _no_fix(self, t: dict[str, Any]) -> str:
        r = _result(t)
        parts = [
            self._error_block(t),
            f"**Why the code is not being changed:** {r.get('summary') or '—'}",
            f"**Root cause:** {r.get('root_cause') or '—'}",
        ]
        if r.get("ops_recommendation"):
            parts.append(f"**What operations should do:** {r['ops_recommendation']}")
        if r.get("related_risks"):
            parts.append(f"**Worth knowing:** {r['related_risks']}")
        if t.get("report"):
            parts.append("---\n" + t["report"].strip())
        parts.append("Ask me here if you disagree, or press **Run the fixer again** with what you'd like changed.")
        return "\n\n".join(parts)

    def _fix_ready(self, t: dict[str, Any]) -> str:
        r = _result(t)
        if t.get("pr_url") and "/pull/" in t["pr_url"]:
            where = f"**Pull request:** {t['pr_url']}"
        elif t.get("pr_url"):
            where = f"**Branch pushed** — open the PR: {t['pr_url']}"
        else:
            base = r.get("base", "main")
            where = f"**Branch:** `{t.get('branch')}` (local) — review with `git diff {base}...{t.get('branch')}`"
        parts = [
            f"**#{t['id']} · {t['project']}** — {r.get('summary') or t['title']}",
            where,
            f"**Root cause:** {r.get('root_cause') or '—'}",
            f"**Tests:** {r.get('tests') or '—'}",
        ]
        if r.get("files_changed"):
            parts.append("**Files:** " + ", ".join(f"`{f}`" for f in r["files_changed"]))
        if r.get("related_risks"):
            parts.append(f"**Might also happen elsewhere:** {r['related_risks']}")
        parts.append(f"Confidence {r.get('confidence', '?')} · {r.get('provider', '')} · ${t.get('cost_usd', 0):.2f}")
        if t.get("report"):
            parts.append("---\n" + t["report"].strip())
        return "\n\n".join(parts)

    def _needs_human(self, t: dict[str, Any], note: str | None) -> str:
        r = _result(t)
        parts = [self._error_block(t), f"**What happened:** {note or t.get('error') or '—'}"]
        if r.get("root_cause"):
            parts.append(f"**What the fixer found:** {r['root_cause']}")
        if t.get("report"):
            parts.append("---\n" + t["report"].strip())
        parts.append("Ask me here for details, or press **Fix** to try again.")
        return "\n\n".join(parts)
