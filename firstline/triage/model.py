"""Tier 2: a small discriminative model that learns from every decision made above it.

It does the job a decision model like Jev does — closed set of labels in,
probabilities out, no text generated — but runs locally for free and learns this
system's own logs: every judge verdict and every correction made on the board is
a training example. Early on it knows nothing and defers everything; as labels
accumulate it settles more lines itself and the judge is asked less.

Mechanics: hashed bag-of-words (unigrams, bigrams, level, structural flags) into
a fixed-width sparse vector, multinomial logistic regression trained online with
AdaGrad. Two heads: verdict (ok / warning / error) and, for errors, kind
(code / infra — whether a fixer should try at all).
"""

from __future__ import annotations

import re
import threading
import zlib
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from firstline.triage.fingerprint import LogEvent
from firstline.triage.rules import _TROUBLE, VERDICTS

DIM = 1 << 18
KINDS = ("code", "infra")
_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_]{1,40}|<[A-Z]+>")
_LR = 0.5
_L2 = 1e-6


def _h(s: str) -> int:
    return zlib.crc32(s.encode("utf-8", "replace")) & (DIM - 1)


@dataclass
class Prediction:
    verdict: str
    confidence: float
    probs: dict[str, float]
    kind: str | None
    kind_confidence: float
    evidence: list[str]


class _Head:
    def __init__(self, classes: tuple[str, ...]) -> None:
        self.classes = classes
        self.w = np.zeros((DIM, len(classes)), dtype=np.float32)
        self.b = np.zeros(len(classes), dtype=np.float32)
        self.g = np.full((DIM, len(classes)), 1e-3, dtype=np.float32)  # AdaGrad accumulators
        self.seen = np.zeros(len(classes), dtype=np.int64)

    def probs(self, idx: np.ndarray, val: np.ndarray) -> np.ndarray:
        z = (self.w[idx] * val[:, None]).sum(axis=0) + self.b
        z -= z.max()
        e = np.exp(z)
        return e / e.sum()

    def learn(self, idx: np.ndarray, val: np.ndarray, label: int, weight: float) -> None:
        p = self.probs(idx, val)
        y = np.zeros_like(p)
        y[label] = 1.0
        grad = (p - y) * weight  # dL/dz
        gw = val[:, None] * grad[None, :] + _L2 * self.w[idx]
        self.g[idx] += gw * gw
        self.w[idx] -= _LR * gw / np.sqrt(self.g[idx])
        self.b -= 0.05 * grad


class TriageModel:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.verdict = _Head(VERDICTS)
        self.kind = _Head(KINDS)
        self._names: dict[int, str] = {}
        self._lock = threading.Lock()
        self._dirty = 0
        self._load()

    # -- features ---------------------------------------------------------------

    def features(self, event: LogEvent, tmpl: str) -> tuple[np.ndarray, np.ndarray]:
        toks = [t.lower() for t in _TOKEN.findall(tmpl)][:400]
        feats: dict[int, float] = {}

        def add(name: str, v: float = 1.0) -> None:
            k = _h(name)
            feats[k] = feats.get(k, 0.0) + v
            if len(self._names) < 100_000:
                self._names.setdefault(k, name)

        for t in toks:
            add(t)
        for a, b in zip(toks, toks[1:]):
            add(f"{a} {b}", 0.7)
        add(f"level={event.level or 'none'}", 2.0)
        add(f"trace={event.has_trace}", 2.0)
        add(f"trouble={bool(_TROUBLE.search(event.text))}", 1.5)
        exc = event.exception()
        if exc:
            add(f"exc={exc.split(':', 1)[0].split('(')[0].strip().lower()}", 2.0)
        add("bias")
        idx = np.fromiter(feats.keys(), dtype=np.int64, count=len(feats))
        val = np.fromiter(feats.values(), dtype=np.float32, count=len(feats))
        norm = float(np.sqrt((val * val).sum())) or 1.0
        return idx, val / norm

    # -- predict / learn -------------------------------------------------------------

    @property
    def samples(self) -> int:
        return int(self.verdict.seen.sum())

    def predict(self, event: LogEvent, tmpl: str) -> Prediction:
        idx, val = self.features(event, tmpl)
        with self._lock:
            p = self.verdict.probs(idx, val)
            k = self.kind.probs(idx, val)
            contrib = self.verdict.w[idx, int(p.argmax())] * val
        top = [self._names.get(int(idx[i]), "?") for i in np.argsort(-contrib)[:4] if contrib[i] > 0]
        best = int(p.argmax())
        verdict = VERDICTS[best]
        kbest = int(k.argmax())
        return Prediction(
            verdict=verdict, confidence=float(p[best]), probs={c: float(x) for c, x in zip(VERDICTS, p)},
            kind=KINDS[kbest] if verdict == "error" else None, kind_confidence=float(k[kbest]), evidence=top,
        )

    def trusted(self, pred: Prediction, min_samples: int, threshold: float) -> bool:
        """May this prediction settle the line without the judge?"""
        if self.samples < min_samples:
            return False
        if self.verdict.seen[VERDICTS.index(pred.verdict)] < 5:
            return False  # never trust a label it has barely seen
        if pred.verdict == "error":
            # A new error template opens a ticket and may start a fix: that call is the judge's.
            # Distinct error templates are few, so this costs little; the model still settles
            # the bulk of new ok/warning lines (and errors too when no judge is configured).
            return False
        return pred.confidence >= threshold

    def learn(self, event: LogEvent, tmpl: str, verdict: str, kind: str | None, weight: float = 1.0) -> None:
        if verdict not in VERDICTS:
            return
        idx, val = self.features(event, tmpl)
        with self._lock:
            # A few passes: one label per template, and templates repeat little.
            for _ in range(3):
                self.verdict.learn(idx, val, VERDICTS.index(verdict), weight)
                if verdict == "error" and kind in KINDS:
                    self.kind.learn(idx, val, KINDS.index(kind), weight)
            self.verdict.seen[VERDICTS.index(verdict)] += 1
            if verdict == "error" and kind in KINDS:
                self.kind.seen[KINDS.index(kind)] += 1
            self._dirty += 1
        if self._dirty >= 10:
            self.save()

    # -- persistence -------------------------------------------------------------------

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp.npz")
            np.savez_compressed(
                tmp, vw=self.verdict.w, vb=self.verdict.b, vg=self.verdict.g, vs=self.verdict.seen,
                kw=self.kind.w, kb=self.kind.b, kg=self.kind.g, ks=self.kind.seen,
            )
            tmp.replace(self.path)
            self._dirty = 0

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            d = np.load(self.path)
            self.verdict.w, self.verdict.b, self.verdict.g, self.verdict.seen = d["vw"], d["vb"], d["vg"], d["vs"]
            self.kind.w, self.kind.b, self.kind.g, self.kind.seen = d["kw"], d["kb"], d["kg"], d["ks"]
        except Exception:  # noqa: BLE001 — a corrupt model is a fresh model, not a crash
            pass

    def stats(self) -> dict[str, object]:
        return {
            "samples": self.samples,
            "by_verdict": {c: int(n) for c, n in zip(VERDICTS, self.verdict.seen)},
            "by_kind": {c: int(n) for c, n in zip(KINDS, self.kind.seen)},
        }
