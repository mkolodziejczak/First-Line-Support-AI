"""Triage end to end with a fake judge: a known trace is settled by rule without the judge;
an ambiguous one reaches the judge carrying the rule's analysis."""

import asyncio
from pathlib import Path

from firstline.config import Config, ProjectConfig
from firstline.db import Store
from firstline.events import bus
from firstline.tickets import Tickets
from firstline.triage.fingerprint import LogEvent
from firstline.triage.judge import JudgeResult
from firstline.triage.model import TriageModel
from firstline.triage.pipeline import Triage
from firstline.triage.rules import Decision
from tests.test_rulepacks import PY, TS_CUSTOM


class FakeJudge:
    label = "fake"

    def __init__(self) -> None:
        self.items = []

    def judge(self, items):
        self.items += items
        return JudgeResult({it.id: Decision("error", "judge", 0.9, kind="code", title="Card declined in checkout")
                            for it in items})


def test_rules_settle_known_traces_and_send_ambiguous_ones_to_the_judge(tmp_path: Path):
    async def run():
        bus.bind(asyncio.get_running_loop())
        cfg = Config(projects=[ProjectConfig(id="p", repo=".", auto_fix=False)])
        cfg.triage.judge.max_wait_s = 0
        store = Store(tmp_path / "db.sqlite")
        judge = FakeJudge()
        triage = Triage(cfg, store, TriageModel(tmp_path / "m.npz"), judge, Tickets(cfg, store))
        triage.start()
        await triage.submit(LogEvent("p", "s", 1.0, PY))
        await triage.submit(LogEvent("p", "s", 2.0, TS_CUSTOM))
        for _ in range(40):
            await asyncio.sleep(0.1)
            if judge.items and not triage._pending:
                break
        await triage.stop()
        return store, judge

    store, judge = asyncio.run(run())
    assert len(judge.items) == 1, "only the ambiguous event goes to the judge"
    assert "PaymentDeclinedError" in judge.items[0].hint
    tickets = {t["title"]: t for t in store.tickets()}
    assert "ZeroDivisionError in average_item_price_cents (shop/pricing.py:16): integer division or modulo by zero" in tickets
    assert "Card declined in checkout" in tickets
    c = store.counters()
    assert c["tier.rule"] == 1 and c["tier.judge"] == 1
