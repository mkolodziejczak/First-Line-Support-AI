"""The board: one ticket per distinct error, moved along by triage, the fixer and you.

Statuses (board columns): new → queued → priming → fixing → review, or
needs_human; done and ignored close a ticket. An error that keeps occurring bumps
its ticket's count; one that comes back after its ticket was closed opens a new
ticket that links to the old one (a regression, or a fix that did not hold).
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from typing import Any

from firstline.config import Config
from firstline.db import OPEN_STATUSES, Store
from firstline.events import bus
from firstline.triage.fingerprint import LogEvent
from firstline.triage.grouping import VERSION as SIG_VERSION
from firstline.triage.grouping import Signature, near, signature
from firstline.triage.judge import Judge, SameIssue
from firstline.triage.rules import Decision, guess_title

# What a developer may do from the board, and where each action leads.
ACTIONS = {
    "fix": ("queued", ("new", "needs_human", "no_fix", "review", "ignored", "done")),
    "ignore": ("ignored", OPEN_STATUSES),
    "close": ("done", OPEN_STATUSES + ("ignored",)),
    "reopen": ("new", ("done", "ignored", "merged")),
    "cancel": ("new", ("queued", "priming", "fixing")),
}


class Tickets:
    def __init__(self, cfg: Config, store: Store) -> None:
        self.cfg = cfg
        self.store = store
        self.on_queued: Any = None  # set by the fixer: wakes it up
        self.on_cancel: Any = None
        self.judge: Judge | None = None  # set by the system: answers "is this the same issue?"
        # Called with (ticket, status, note) on every status change, and with status "created"
        # for a new ticket: the inbox and the project memory listen here.
        self.hooks: list[Callable[[dict[str, Any], str, str | None], None]] = []
        self._last_bump_publish: dict[int, float] = {}

    def _notify(self, ticket_id: int, status: str, note: str | None) -> None:
        t = self.store.ticket(ticket_id)
        if not t:
            return
        for hook in self.hooks:
            try:
                hook(t, status, note)
            except Exception as exc:  # noqa: BLE001 — a listener never breaks the board
                bus.publish("system", {"level": "error", "text": f"ticket hook failed: {exc}"})

    def publish(self, ticket_id: int) -> dict[str, Any] | None:
        t = self.store.ticket(ticket_id)
        if t:
            bus.publish("ticket", t)
        return t

    def event(self, ticket_id: int, kind: str, text: str, data: Any = None) -> None:
        e = self.store.add_ticket_event(ticket_id, kind, text, data)
        bus.publish("ticket_event", e)

    def set_status(self, ticket_id: int, status: str, note: str | None = None, **fields: Any) -> None:
        self.store.update_ticket(ticket_id, status=status, **fields)
        if note:
            self.event(ticket_id, "status", note, {"status": status})
        self.publish(ticket_id)
        self._notify(ticket_id, status, note)

    # -- from triage -----------------------------------------------------------------

    def _bump(self, ticket_id: int, ts: float, n: int) -> None:
        for _ in range(n):
            self.store.bump_ticket(ticket_id, ts)
        # Throttled: a hot error must not flood the board with updates.
        now = time.monotonic()
        if now - self._last_bump_publish.get(ticket_id, 0) > 1.0:
            self._last_bump_publish[ticket_id] = now
            self.publish(ticket_id)

    def on_error(self, ev: LogEvent, fp: str, d: Decision, n: int) -> None:
        fprow = self.store.get_fp(ev.project, fp) or {}
        existing = self.store.ticket(fprow["ticket_id"]) if fprow.get("ticket_id") else None
        if existing and existing["status"] not in ("done", "merged"):
            self._bump(existing["id"], ev.ts, n)
            return

        # A log template seen for the first time: which issue is it? (grouping.py)
        sig = signature(ev.project, ev.text)
        group = self.store.ticket_for_group(ev.project, sig.key)
        if group and group["status"] != "done":
            self.store.set_fp_ticket(ev.project, fp, group["id"])
            self.event(group["id"], "grouped", f"Another variant of this error was grouped here (same signature: {sig.text}).",
                       {"fingerprint": fp})
            self._bump(group["id"], ev.ts, n)
            return
        closed = existing if existing and existing["status"] == "done" else group
        recurrence_of = closed["id"] if closed and closed["status"] == "done" else None

        candidates = [t for t in self.store.tickets_with_status(*OPEN_STATUSES)
                      if t["project"] == ev.project and isinstance(t.get("signature"), dict)
                      and t["status"] != "grouping" and near(sig.to_json(), t["signature"])][-3:]
        if candidates and self.judge is not None:
            tid = self._create(ev, fp, d, n, recurrence_of, sig, status="grouping")
            self.event(tid, "grouping", "Shares its exception or innermost frame with "
                       + ", ".join(f"#{c['id']}" for c in candidates) + " — asking the judge whether it is the same issue.")
            threading.Thread(target=self._check_duplicates, args=(tid, ev, sig, candidates, d), daemon=True).start()
            return
        tid = self._create(ev, fp, d, n, recurrence_of, sig)
        self._finalize(tid, d)

    def _check_duplicates(self, tid: int, ev: LogEvent, sig: Signature, candidates: list[dict[str, Any]], d: Decision) -> None:
        new = {"signature": sig.to_json(), "text": ev.text}
        reasons = []
        for c in reversed(candidates):  # most recent first
            try:
                r = self.judge.same_issue(new, c)
            except Exception as exc:  # noqa: BLE001
                r = SameIssue(None, reason=str(exc)[:200])
            self.store.incr("judge.same_calls")
            self.store.incr("judge.cost_usd", r.cost_usd)
            t = self.store.ticket(tid)
            if not t or t["status"] != "grouping":  # a developer acted on it meanwhile
                return
            if r.same and r.confidence >= self.cfg.triage.judge.same_issue_threshold:
                self.merge(tid, c["id"], f"the judge found it is the same issue (p={r.confidence:.2f}): {r.reason}")
                return
            reasons.append(f"#{c['id']}: " + ("different issue" if r.same is False else "undecided") + f" — {r.reason}")
        self.event(tid, "grouping", "Not a duplicate. " + " · ".join(reasons))
        self.store.update_ticket(tid, status="new")
        self._finalize(tid, d)

    def merge(self, dup_id: int, into_id: int, why: str) -> None:
        """Fold one ticket into another: its occurrences and log templates move over."""
        dup, into = self.store.ticket(dup_id), self.store.ticket(into_id)
        if not dup or not into or dup_id == into_id:
            return
        self.store.move_fingerprints(dup_id, into_id)
        self.store.update_ticket(into_id, occurrences=into["occurrences"] + dup["occurrences"],
                                 first_seen=min(into["first_seen"], dup["first_seen"]),
                                 last_seen=max(into["last_seen"], dup["last_seen"]))
        sig_text = (dup.get("signature") or {}).get("text") if isinstance(dup.get("signature"), dict) else None
        self.event(into_id, "merged", f"#{dup_id} was merged into this ticket — {why}",
                   {"from": dup_id, "signature": sig_text})
        self.set_status(dup_id, "merged", f"Merged into #{into_id} — {why}", duplicate_of=into_id)
        self.publish(into_id)

    def regroup(self) -> int:
        """Startup: give older tickets a signature and fold open tickets that share one.
        The ticket kept is the one furthest along (a PR in review beats a new ticket), then the oldest."""
        tickets = self.store.tickets()
        for t in tickets:
            old = t.get("signature") if isinstance(t.get("signature"), dict) else {}
            if not t.get("group_key") or old.get("version") != SIG_VERSION:
                sig = signature(t["project"], t["sample"])
                self.store.update_ticket(t["id"], group_key=sig.key, signature=json.dumps(sig.to_json()))
                t["group_key"], t["signature"] = sig.key, sig.to_json()
        rank = {"review": 0, "needs_human": 1, "no_fix": 1, "queued": 2, "new": 3}
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for t in tickets:
            if t["status"] in rank:
                groups.setdefault((t["project"], t["group_key"]), []).append(t)
        # A trace whose exception line was lost (logged before multi-line assembly knew every
        # language) cannot match on type: identical app frames are enough to call it the same.
        by_frames: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for members in list(groups.values()):
            for t in members:
                s = t.get("signature") if isinstance(t.get("signature"), dict) else {}
                if s.get("kind") == "trace" and s.get("frames"):
                    by_frames.setdefault((t["project"], s.get("language") or "", "|".join(s["frames"])), []).append(t)
        for same in by_frames.values():
            known = [t for t in same if t["signature"].get("exception")]
            for t in same:
                if not t["signature"].get("exception") and known:
                    groups.setdefault((t["project"], known[0]["group_key"]), [])
                    groups[(t["project"], t["group_key"])].remove(t)
                    groups[(t["project"], known[0]["group_key"])].append({**t, "_lost_exception": True})
        merged = 0
        for members in groups.values():
            members.sort(key=lambda t: (rank[t["status"]], bool(t.get("_lost_exception")), t["id"]))
            for other in members[1:]:
                self.merge(other["id"], members[0]["id"], "same signature (regrouped when signatures were introduced): "
                           + str((other.get("signature") or {}).get("text", "")))
                merged += 1
        for t in self.store.tickets_with_status("grouping"):  # interrupted by a restart: decide without the judge
            self.store.update_ticket(t["id"], status="new")
            self._finalize(t["id"], Decision("error", "rule", 1.0, kind=t["kind"]))
        return merged

    def _create(self, ev: LogEvent, fp: str, d: Decision, n: int, recurrence_of: int | None = None,
                sig: Signature | None = None, status: str = "new") -> int:
        title = d.title or guess_title(ev)
        sig = sig or signature(ev.project, ev.text)
        tid = self.store.create_ticket(
            project=ev.project, fingerprint=fp, title=title, kind=d.kind or "code",
            severity="critical" if ev.level == "critical" else "error", status=status, occurrences=n,
            first_seen=ev.ts, last_seen=ev.ts, sample=ev.text[:20000], reason=d.reason, recurrence_of=recurrence_of,
            group_key=sig.key, signature=json.dumps(sig.to_json()),
        )
        self.store.set_fp_ticket(ev.project, fp, tid)
        why = f"Classified as error by {d.tier} ({d.confidence:.2f}): {d.reason or ''}".strip()
        self.event(tid, "created", why, {"tier": d.tier, "kind": d.kind, "signature": sig.text})
        if recurrence_of:
            self.event(tid, "recurrence", f"This error came back after #{recurrence_of} was closed.", {"of": recurrence_of})
        self.publish(tid)
        return tid

    def _finalize(self, tid: int, d: Decision) -> None:
        """A ticket that is definitely its own issue: tell the developer, start the fixer."""
        t = self.store.ticket(tid)
        if not t:
            return
        project = self.cfg.project(t["project"])
        self.publish(tid)
        self._notify(tid, "created", t.get("reason"))
        if not (project and self.cfg.auto_fix(project)):
            return
        if (d.kind or "code") == "code":
            self.set_status(tid, "queued", "Queued for the fixer automatically.")
        elif self.cfg.fixer.investigate_infra:
            self.set_status(tid, "queued", "Triage thinks this is an infrastructure problem. Queued for the fixer to "
                                           "check whether the code should handle it better, or whether it is one for ops.")
        else:
            self.event(tid, "note", "Looks environmental (infra), so it is not sent to the fixer automatically. "
                                    "Use 'Send to the fixer' to send it anyway.")
            return
        if self.on_queued:
            self.on_queued()

    def queue_uninvestigated(self) -> int:
        """Startup: infrastructure tickets that were left alone before the fixer looked at those too."""
        if not self.cfg.fixer.investigate_infra:
            return 0
        n = 0
        for t in self.store.tickets_with_status("new"):
            project = self.cfg.project(t["project"])
            if t["kind"] == "infra" and project and self.cfg.auto_fix(project):
                self.set_status(t["id"], "queued", "Queued for the fixer, which now checks infrastructure errors too: "
                                                   "should the code handle this better, or is it one for ops?")
                n += 1
        if n and self.on_queued:
            self.on_queued()
        return n

    def on_correction(self, project: str, fp: str, verdict: str, kind: str | None, ev: LogEvent, title: str | None) -> None:
        fprow = self.store.get_fp(project, fp) or {}
        t = self.store.ticket(fprow["ticket_id"]) if fprow.get("ticket_id") else None
        if verdict != "error":
            if t and t["status"] in OPEN_STATUSES:
                if t["status"] in ("queued", "priming", "fixing") and self.on_cancel:
                    self.on_cancel(t["id"])
                self.set_status(t["id"], "ignored", f"A developer marked this as '{verdict}', not an error.")
            return
        if t and t["status"] in OPEN_STATUSES:
            if kind and kind != t["kind"]:
                self.store.update_ticket(t["id"], kind=kind)
                self.event(t["id"], "note", f"A developer re-classified this as {kind}.")
                self.publish(t["id"])
                project = self.cfg.project(project_id := t["project"])
                if kind == "code" and t["status"] == "new" and project and self.cfg.auto_fix(project):
                    self.set_status(t["id"], "queued", f"Queued for the fixer ({project_id} auto-fixes code errors).")
                    if self.on_queued:
                        self.on_queued()
            return
        if t and t["status"] == "ignored":
            self.act(t["id"], "reopen")
            return
        ev.ts = fprow.get("last_seen") or ev.ts
        d = Decision("error", "human", 1.0, kind=kind, title=title, reason="marked as an error by a developer")
        self._finalize(self._create(ev, fp, d, max(1, int(fprow.get("count") or 1))), d)

    # -- from the board ------------------------------------------------------------------

    def act(self, ticket_id: int, action: str) -> dict[str, Any]:
        t = self.store.ticket(ticket_id)
        if not t:
            raise KeyError(f"no ticket #{ticket_id}")
        if action not in ACTIONS:
            raise ValueError(f"unknown action {action!r}")
        target, allowed_from = ACTIONS[action]
        if t["status"] not in allowed_from:
            raise ValueError(f"cannot {action} a ticket that is {t['status']}")
        if action == "cancel" and self.on_cancel:
            self.on_cancel(ticket_id)
        notes = {
            "fix": "Sent to the fixer by a developer.",
            "ignore": "Ignored by a developer.",
            "close": "Closed by a developer.",
            "reopen": "Reopened by a developer.",
            "cancel": "Fix cancelled by a developer.",
        }
        self.set_status(ticket_id, target, notes[action])
        if target == "queued" and self.on_queued:
            self.on_queued()
        return self.store.ticket(ticket_id) or {}
