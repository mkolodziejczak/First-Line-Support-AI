"""Tier 3: the judge — asked only about templates the rules and the model could not settle.

``CliJudge`` runs a coding-agent CLI headless on your subscription (Claude Code by
default, any provider from ``firstline.providers``), one call per *batch* of new
templates, with no tools: it reads, decides, answers in JSON.

``SystemOneJudge`` speaks to a SystemOne-style decision endpoint (Jev, Microsoft
Decision-1, or a self-hosted decider): text in, closed questions with fixed
options, a choice and probabilities out. Untested against a live server; the
request/response mapping is isolated in ``_ask`` so it is one place to adjust.
"""

from __future__ import annotations

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import httpx

from firstline.config import JudgeConfig
from firstline.providers import AgentRequest, get_provider
from firstline.triage.rules import VERDICTS, Decision

_MAX_TEXT = 2500


@dataclass
class JudgeItem:
    id: str
    project: str
    project_hint: str
    source: str
    level: str | None
    text: str
    hint: str | None = None  # the rule tier's reading of an event it could not settle


@dataclass
class JudgeResult:
    decisions: dict[str, Decision]
    cost_usd: float = 0.0
    error: str | None = None
    duration_s: float = 0.0


@dataclass
class SameIssue:
    same: bool | None  # None = could not decide
    confidence: float = 0.0
    reason: str = ""
    cost_usd: float = 0.0


class Judge(Protocol):
    label: str

    def judge(self, items: list[JudgeItem]) -> JudgeResult: ...

    def same_issue(self, new: dict[str, Any], existing: dict[str, Any]) -> SameIssue: ...


SAME_PROMPT = """You group production errors into tickets. Two errors raise the SAME exception type, but from
DIFFERENT functions. Decide whether they are the same issue: one underlying root cause, such that a single
code change would stop both (for example, both crash because the same field is unexpectedly None for the
same kind of input). If they are two independent defects that merely share an exception type, they are
different issues. Sharing an exception type is not evidence on its own; look at the messages and at
what each function does with its data.

            NEW error                         EXISTING ticket #{tid}
exception   {n_exc:<33} {o_exc}
message     {n_msg}
            vs {o_msg}
raised in   {n_top:<33} {o_top}
call path   {n_path}
            vs {o_path}

NEW error (end of the trace):
{new_text}

EXISTING ticket #{tid} — {title} (end of the trace):
{old_text}

Answer with ONLY this JSON, nothing else:
{{"same": true|false, "confidence": 0.0-1.0, "reason": "one sentence naming the shared root cause, or why they differ"}}
Do not use any tools.
"""


def _tail(text: str, n: int = 24) -> str:
    return "\n".join(text.strip().splitlines()[-n:])[:_MAX_TEXT]


def _same_prompt(new: dict[str, Any], existing: dict[str, Any]) -> str:
    ns, os_ = new["signature"], existing.get("signature") or {}
    nf, of = ns.get("frames") or ["?"], os_.get("frames") or ["?"]
    return SAME_PROMPT.format(
        tid=existing["id"], title=existing["title"],
        n_exc=str(ns.get("exception")), o_exc=str(os_.get("exception")),
        n_msg=ns.get("message") or "-", o_msg=os_.get("message") or "-",
        n_top=nf[0], o_top=of[0], n_path=" ← ".join(nf), o_path=" ← ".join(of),
        new_text=_tail(new["text"]), old_text=_tail(existing["sample"]),
    )


PROMPT = """You are the triage stage of a first-line support system. Each item below is one log event
(possibly multi-line, e.g. a stack trace) from a software project. Variable parts may be masked.

For every item decide:
- "verdict": "error" if it signals a real fault someone must act on (an unhandled exception, a failed
  operation that should have succeeded, data corruption, a crash). "warning" if it is a degraded or
  suspicious condition that is not itself a failure (retries that succeeded, slow requests, deprecations,
  handled/expected errors such as validation rejections or 404s). "ok" for normal operation.
- "kind" (errors only): "code" if the likely cause is a bug a code change could fix; "infra" if it is
  environmental (network, upstream service down, disk, memory, credentials, config outside the repo).
- "title" (errors only): a short ticket title naming the failure and where it happens, max 90 chars.
- "confidence": 0..1.
- "reason": one short sentence.

Answer with ONLY a JSON array, one object per item, in this exact shape and nothing else:
[{"id": "...", "verdict": "ok|warning|error", "kind": "code|infra|null", "title": "...", "confidence": 0.0, "reason": "..."}]

Some items carry "rule_analysis": what the rule-based classifier recognised (language, exception,
the app frame) and why it could not decide. Use it, but judge for yourself.

Do not use any tools. Do not read files. The items:
"""


class CliJudge:
    def __init__(self, cfg: JudgeConfig, workdir: Path) -> None:
        self.cfg = cfg
        self.workdir = workdir
        try:
            model = get_provider(cfg.provider).resolve_model(cfg.model)
        except KeyError:
            model = cfg.model
        self.label = f"{cfg.provider}:{model or 'default'}"

    def judge(self, items: list[JudgeItem]) -> JudgeResult:
        started = time.monotonic()
        payload = [
            {"id": it.id, "project": it.project, "project_hint": it.project_hint or None, "source": it.source,
             "level": it.level, "rule_analysis": it.hint, "event": it.text[:_MAX_TEXT]}
            for it in items
        ]
        prompt = PROMPT + json.dumps(payload, indent=1, ensure_ascii=False)
        self.workdir.mkdir(parents=True, exist_ok=True)
        out = self.workdir / "transcripts" / f"judge-{int(time.time() * 1000)}.jsonl"
        provider = get_provider(self.cfg.provider)
        req = AgentRequest(
            prompt=prompt, model=self.cfg.model, working_dir=str(self.workdir), output_file=str(out),
            timeout_s=self.cfg.timeout_s, allowed_tools=[], permission_mode="default",
            disallowed_tools=["Bash", "Edit", "Write", "MultiEdit", "NotebookEdit", "WebFetch", "WebSearch", "Task"],
            options={"max_turns": 2},
        )
        resp = provider.run(req)
        dur = time.monotonic() - started
        if not resp.success:
            return JudgeResult({}, resp.usage.cost_usd, f"{self.label}: {resp.output}", dur)
        try:
            rows = _json_array(resp.output)
        except ValueError as exc:
            return JudgeResult({}, resp.usage.cost_usd, f"{self.label}: unreadable answer ({exc})", dur)
        return JudgeResult(_decisions(rows), resp.usage.cost_usd, None, dur)

    def same_issue(self, new: dict[str, Any], existing: dict[str, Any]) -> SameIssue:
        self.workdir.mkdir(parents=True, exist_ok=True)
        out = self.workdir / "transcripts" / f"same-{int(time.time() * 1000)}.jsonl"
        req = AgentRequest(
            prompt=_same_prompt(new, existing), model=self.cfg.same_issue_model or self.cfg.model,
            working_dir=str(self.workdir), output_file=str(out),
            timeout_s=self.cfg.timeout_s, allowed_tools=[], permission_mode="default",
            disallowed_tools=["Bash", "Edit", "Write", "MultiEdit", "NotebookEdit", "WebFetch", "WebSearch", "Task"],
            options={"max_turns": 2},
        )
        resp = get_provider(self.cfg.provider).run(req)
        if not resp.success:
            return SameIssue(None, reason=f"{self.label}: {resp.output[:200]}", cost_usd=resp.usage.cost_usd)
        m = re.search(r"\{.*\}", resp.output, re.DOTALL)
        try:
            d = json.loads(m.group(0)) if m else {}
            return SameIssue(bool(d["same"]), float(d.get("confidence", 0.8)), str(d.get("reason", ""))[:300],
                             resp.usage.cost_usd)
        except (KeyError, ValueError, TypeError):
            return SameIssue(None, reason=f"{self.label}: unreadable answer", cost_usd=resp.usage.cost_usd)


class SystemOneJudge:
    """A SystemOne decision endpoint: one request per item, run in parallel."""

    QUESTIONS = [
        {"id": "verdict", "question": "Is this log event a real error someone must act on, a warning, or normal operation?",
         "options": list(VERDICTS)},
        {"id": "kind", "question": "If it is an error: is it a code bug a code change could fix, or an infrastructure/environment problem?",
         "options": ["code", "infra"]},
    ]

    def __init__(self, cfg: JudgeConfig) -> None:
        if not cfg.url:
            raise ValueError("triage.judge.url is required for a systemone judge")
        self.cfg = cfg
        self.label = f"systemone:{cfg.model or cfg.url}"
        key = os.environ.get(cfg.api_key_env, "") if cfg.api_key_env else ""
        self._headers = {"Authorization": f"Bearer {key}"} if key else {}

    def _ask(self, client: httpx.Client, it: JudgeItem) -> tuple[str, Decision | None]:
        state = (f"project: {it.project}\n{it.project_hint}\nlevel: {it.level}\n"
                 + (f"rule analysis: {it.hint}\n" if it.hint else "") + f"\n{it.text[:_MAX_TEXT]}")
        body = {"model": self.cfg.model, "state": state, "questions": self.QUESTIONS}
        r = client.post(self.cfg.url, json=body, headers=self._headers, timeout=self.cfg.timeout_s)
        r.raise_for_status()
        data = r.json()
        answers = {a.get("id") or a.get("question_id"): a for a in (data.get("answers") or data.get("decisions") or [])}
        v = answers.get("verdict") or {}
        k = answers.get("kind") or {}
        verdict = v.get("choice") or v.get("answer")
        if verdict not in VERDICTS:
            return it.id, None
        probs = v.get("probabilities") or v.get("scores") or {}
        conf = float(probs.get(verdict, v.get("probability", 0.8)) if isinstance(probs, dict) else v.get("probability", 0.8))
        kind = (k.get("choice") or k.get("answer")) if verdict == "error" else None
        return it.id, Decision(verdict, "judge", conf, kind=kind if kind in ("code", "infra") else "code",
                               reason=f"{self.label} p={conf:.2f}")

    def judge(self, items: list[JudgeItem]) -> JudgeResult:
        started = time.monotonic()
        out: dict[str, Decision] = {}
        errors: list[str] = []
        with httpx.Client() as client, ThreadPoolExecutor(max_workers=8) as pool:
            for fut in [pool.submit(self._ask, client, it) for it in items]:
                try:
                    iid, d = fut.result()
                    if d:
                        out[iid] = d
                except Exception as exc:  # noqa: BLE001
                    errors.append(str(exc))
        return JudgeResult(out, 0.0, "; ".join(errors[:3]) or None, time.monotonic() - started)

    def same_issue(self, new: dict[str, Any], existing: dict[str, Any]) -> SameIssue:
        body = {"model": self.cfg.model, "state": _same_prompt(new, existing).split("Answer with ONLY")[0],
                "questions": [{"id": "same", "question": "Is the NEW error the same issue as the EXISTING ticket?",
                               "options": ["same", "different"]}]}
        try:
            r = httpx.post(self.cfg.url, json=body, headers=self._headers, timeout=self.cfg.timeout_s)
            r.raise_for_status()
            data = r.json()
            a = next(iter(data.get("answers") or data.get("decisions") or []), {})
            choice = a.get("choice") or a.get("answer")
            probs = a.get("probabilities") or a.get("scores") or {}
            conf = float(probs.get(choice, a.get("probability", 0.8))) if isinstance(probs, dict) else 0.8
            return SameIssue(choice == "same" if choice in ("same", "different") else None, conf, f"{self.label} p={conf:.2f}")
        except (httpx.HTTPError, ValueError) as exc:
            return SameIssue(None, reason=str(exc)[:200])


def _json_array(text: str) -> list[dict]:
    m = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", text, re.DOTALL)
    s = m.group(1) if m else text[text.find("["): text.rfind("]") + 1]
    if not s:
        raise ValueError("no JSON array in the answer")
    data = json.loads(s)
    if not isinstance(data, list):
        raise ValueError("answer is not a JSON array")
    return [d for d in data if isinstance(d, dict)]


def _decisions(rows: list[dict]) -> dict[str, Decision]:
    out: dict[str, Decision] = {}
    for r in rows:
        verdict = str(r.get("verdict", "")).lower()
        if verdict not in VERDICTS or "id" not in r:
            continue
        kind = str(r.get("kind") or "").lower()
        try:
            conf = max(0.0, min(1.0, float(r.get("confidence", 0.8))))
        except (TypeError, ValueError):
            conf = 0.8
        out[str(r["id"])] = Decision(
            verdict=verdict, tier="judge", confidence=conf,
            kind=(kind if kind in ("code", "infra") else "code") if verdict == "error" else None,
            title=(str(r.get("title") or "").strip()[:140] or None) if verdict == "error" else None,
            reason=str(r.get("reason") or "").strip()[:300] or None,
        )
    return out


def make_judge(cfg: JudgeConfig, workdir: Path) -> Judge | None:
    if cfg.type == "none":
        return None
    if cfg.type == "systemone":
        return SystemOneJudge(cfg)
    return CliJudge(cfg, workdir)
