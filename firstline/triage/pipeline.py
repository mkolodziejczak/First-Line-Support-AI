"""The triage pipeline: cache → rules → model → judge, cheapest first.

Each event is fingerprinted; a fingerprint decided once is never decided again
(``cache``). New fingerprints go to the rules, then to the model, and only what
neither can settle waits for the judge, batched. Every decision made above the
model is fed back into it as a training example, so the share of lines that
reach the judge falls as the system sees more of a project's logs.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

from firstline.config import Config
from firstline.db import Store
from firstline.events import bus
from firstline.triage.fingerprint import LogEvent, fingerprint, from_json, parse_level, template
from firstline.triage.judge import Judge, JudgeItem
from firstline.triage.model import TriageModel
from firstline.triage.rules import Ambiguous, Decision, Rules


@dataclass
class _Pending:
    project: str
    fp: str
    tmpl: str
    event: LogEvent
    log_ids: list[int] = field(default_factory=list)
    since: float = field(default_factory=time.monotonic)
    hint: str | None = None  # what the rules made of it, for the judge
    suggested: Decision | None = None  # the rules' answer if the judge gives none


class Triage:
    def __init__(self, cfg: Config, store: Store, model: TriageModel, judge: Judge | None, tickets: Any) -> None:
        self.cfg = cfg
        self.store = store
        self.model = model
        self.judge = judge
        self.tickets = tickets
        self.queue: asyncio.Queue[LogEvent] = asyncio.Queue(maxsize=20_000)
        self._rules = {p.id: Rules(p) for p in cfg.projects}
        self._pending: dict[tuple[str, str], _Pending] = {}
        self._judging = False
        self._tasks: list[asyncio.Task[None]] = []
        self._bg: set[asyncio.Task[None]] = set()
        self.judge_status = {"state": "idle", "last_error": None, "last_batch": 0, "last_duration_s": 0.0}

    # -- lifecycle -----------------------------------------------------------------

    async def submit(self, event: LogEvent) -> None:
        await self.queue.put(event)

    def start(self) -> None:
        self._tasks += [asyncio.create_task(self._consume()), asyncio.create_task(self._judge_loop())]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self.model.save()

    # -- per event -------------------------------------------------------------------

    async def _consume(self) -> None:
        while True:
            ev = await self.queue.get()
            try:
                self._handle(ev)
            except Exception as exc:  # noqa: BLE001 — one bad line never stops triage
                bus.publish("system", {"level": "error", "text": f"triage failed on a line: {exc}"})

    def _handle(self, ev: LogEvent) -> None:
        parsed = from_json(ev.first_line) if "\n" not in ev.text else None
        if parsed:
            ev.text, ev.level = parsed
        if ev.level is None:
            ev.level = parse_level(ev.text)
        tmpl = template(ev.text)
        fp = fingerprint(ev.project, tmpl)
        row = self.store.touch_fp(ev.project, fp, tmpl, ev.text[:8000], ev.ts)
        lid = self.store.add_log(ev.ts, ev.project, ev.source, ev.level, ev.text, fp)
        self.store.incr("lines")
        bus.publish("log", {"id": lid, "ts": ev.ts, "project": ev.project, "source": ev.source,
                            "level": ev.level, "text": ev.text, "fp": fp, "count": row.get("count", 1)})

        if row.get("verdict"):  # decided before
            d = Decision(row["verdict"], "cache", row.get("confidence") or 1.0, kind=row.get("kind"),
                         title=row.get("title"), reason=f"seen {row.get('count', 1)}× — decided by {row.get('tier')}")
            self._apply(ev, fp, d, [lid], first=False)
            return
        key = (ev.project, fp)
        if key in self._pending:  # already waiting for the judge
            self._pending[key].log_ids.append(lid)
            self._publish_pending(self._pending[key])
            return

        d = self._rules.get(ev.project, Rules(None)).decide(ev)
        if isinstance(d, Ambiguous):
            # Recognised but not settled: straight to the judge, with the rules' reading.
            if self.judge is None:
                self._apply(ev, fp, d.suggested, [lid], first=True)
                return
            p = _Pending(ev.project, fp, tmpl, ev, [lid], hint=d.hint, suggested=d.suggested)
            self._pending[key] = p
            self._publish_pending(p, reason=d.hint)
            return
        if d:
            self.model.learn(ev, tmpl, d.verdict, d.kind, weight=0.3)
            self._apply(ev, fp, d, [lid], first=True)
            return

        pred = self.model.predict(ev, tmpl)
        mc = self.cfg.triage.model
        # Never let the cheap tier quietly downgrade an explicit WARNING/ERROR line to ok.
        downgrade = pred.verdict == "ok" and ev.level in ("warning", "error", "critical")
        trusted = (self.model.trusted(pred, mc.min_samples, mc.confidence) and not downgrade) or (
            self.judge is None and pred.verdict == "error" and self.model.samples >= mc.min_samples
            and pred.confidence >= mc.confidence and pred.kind_confidence >= 0.75)
        if trusted or self.judge is None:
            if not trusted:
                d = self._rules.get(ev.project, Rules(None)).prior(ev)
            else:
                prior = self._rules.get(ev.project, Rules(None)).prior(ev)
                d = Decision(pred.verdict, "model", pred.confidence, kind=pred.kind,
                             title=prior.title if pred.verdict == "error" else None,
                             reason=f"model p={pred.confidence:.2f} · " + ", ".join(pred.evidence[:3]))
            self._apply(ev, fp, d, [lid], first=True)
            return

        p = _Pending(ev.project, fp, tmpl, ev, [lid])
        self._pending[key] = p
        self._publish_pending(p, model=pred.__dict__)

    def _publish_pending(self, p: _Pending, model: dict[str, Any] | None = None, reason: str | None = None) -> None:
        bus.publish("triage", {"project": p.project, "fp": p.fp, "log_ids": p.log_ids[-1:], "verdict": "pending",
                               "tier": "judge", "confidence": None,
                               "reason": f"ambiguous for the rules → judge · {reason}" if reason else "waiting for the judge",
                               "model": model, "count": len(p.log_ids)})

    def _apply(self, ev: LogEvent, fp: str, d: Decision, log_ids: list[int], *, first: bool) -> None:
        self.store.set_log_verdicts(log_ids, d.verdict, d.tier, d.confidence)
        if first:
            self.store.set_fp_verdict(ev.project, fp, verdict=d.verdict, kind=d.kind, title=d.title, reason=d.reason,
                                      tier=d.tier, confidence=d.confidence, human=d.tier == "human")
        self.store.incr(f"tier.{d.tier}", len(log_ids))
        self.store.incr(f"verdict.{d.verdict}", len(log_ids))
        bus.publish("triage", {"project": ev.project, "fp": fp, "log_ids": log_ids, "verdict": d.verdict,
                               "tier": d.tier, "confidence": d.confidence, "kind": d.kind, "title": d.title,
                               "reason": d.reason, "first": first})
        if d.verdict == "error":
            self.tickets.on_error(ev, fp, d, len(log_ids))

    # -- judge -------------------------------------------------------------------------

    async def _judge_loop(self) -> None:
        jc = self.cfg.triage.judge
        while True:
            await asyncio.sleep(0.5)
            if self._judging or not self._pending or self.judge is None:
                continue
            oldest = min(p.since for p in self._pending.values())
            if len(self._pending) < jc.batch_size and time.monotonic() - oldest < jc.max_wait_s:
                continue
            batch = list(self._pending.values())[: jc.batch_size]
            self._judging = True
            task = asyncio.create_task(self._run_judge(batch))
            self._bg.add(task)
            task.add_done_callback(self._bg.discard)

    async def _run_judge(self, batch: list[_Pending]) -> None:
        assert self.judge is not None
        items = [
            JudgeItem(id=p.fp, project=p.project,
                      project_hint=(self.cfg.project(p.project).description if self.cfg.project(p.project) else ""),
                      source=p.event.source, level=p.event.level, text=p.tmpl, hint=p.hint)
            for p in batch
        ]
        self.judge_status.update(state="judging", last_batch=len(items))
        bus.publish("judge", {"state": "judging", "items": len(items), "judge": self.judge.label})
        try:
            result = await asyncio.to_thread(self.judge.judge, items)
        except Exception as exc:  # noqa: BLE001
            from firstline.triage.judge import JudgeResult

            result = JudgeResult({}, 0.0, str(exc))
        finally:
            self._judging = False
        self.store.incr("judge.calls")
        self.store.incr("judge.items", len(items))
        self.store.incr("judge.cost_usd", result.cost_usd)
        self.judge_status.update(state="idle", last_error=result.error, last_duration_s=round(result.duration_s, 1))
        bus.publish("judge", {"state": "idle", "items": len(items), "decided": len(result.decisions),
                              "error": result.error, "duration_s": round(result.duration_s, 1),
                              "cost_usd": result.cost_usd, "judge": self.judge.label})
        for p in batch:
            self._pending.pop((p.project, p.fp), None)
            d = result.decisions.get(p.fp)
            if d:
                if d.verdict == "error" and not d.title:
                    d.title = (p.suggested.title if p.suggested else None) or (
                        self._rules[p.project].prior(p.event).title if p.project in self._rules else None)
                self.model.learn(p.event, p.tmpl, d.verdict, d.kind)
            else:
                d = p.suggested or (self._rules.get(p.project) or Rules(None)).prior(p.event)
                if result.error:
                    d.reason = f"{d.reason} — judge failed: {result.error[:160]}"
            self._apply(p.event, p.fp, d, p.log_ids, first=True)

    # -- corrections from the board ------------------------------------------------------

    def correct(self, project: str, fp: str, verdict: str, kind: str | None) -> dict[str, Any] | None:
        row = self.store.get_fp(project, fp)
        if not row:
            return None
        ev = LogEvent(project=project, source="correction", ts=time.time(), text=row["sample"],
                      level=parse_level(row["sample"]))
        kind = kind if verdict == "error" else None
        title = row.get("title") or ((self._rules.get(project) or Rules(None)).prior(ev).title if verdict == "error" else None)
        self.store.set_fp_verdict(project, fp, verdict=verdict, kind=kind, title=title,
                                  reason="corrected by a developer", tier="human", confidence=1.0, human=True)
        self.model.learn(ev, row["template"], verdict, kind, weight=3.0)
        self.store.incr("corrections")
        bus.publish("triage", {"project": project, "fp": fp, "log_ids": [], "verdict": verdict, "tier": "human",
                               "confidence": 1.0, "kind": kind, "title": title, "reason": "corrected by a developer",
                               "first": True})
        self.tickets.on_correction(project, fp, verdict, kind, ev, title)
        return self.store.get_fp(project, fp)

    def stats(self) -> dict[str, Any]:
        return {"pending": len(self._pending), "queue": self.queue.qsize(), "judge": dict(self.judge_status),
                "judge_label": self.judge.label if self.judge else "none", "model": self.model.stats()}
