"""Grouping errors into tickets: signatures in code, the judge only for near-duplicates."""

import time
from pathlib import Path

from firstline.config import Config, ProjectConfig
from firstline.db import Store
from firstline.tickets import Tickets
from firstline.triage.fingerprint import LogEvent
from firstline.triage.grouping import near, signature
from firstline.triage.judge import SameIssue
from firstline.triage.rules import Decision
from tests.test_rulepacks import JAVA, PY


def _py(line: int = 16, func: str = "average_item_price_cents", exc: str = "ZeroDivisionError: integer division or modulo by zero",
        order: int = 4812) -> str:
    return (PY.replace("line 16, in average_item_price_cents", f"line {line}, in {func}")
              .replace("ZeroDivisionError: integer division or modulo by zero", exc)
              .replace("4812", str(order)))


def test_signature_ignores_line_numbers_messages_and_logging_shape():
    a = signature("p", _py())
    assert a.kind == "trace" and a.exception == "ZeroDivisionError"
    assert a.frames == ["pricing.py:average_item_price_cents", "checkout.py:checkout"]  # innermost first, no flask
    assert signature("p", _py(line=19, order=77)).key == a.key  # a deploy moved the line; another order id
    assert signature("p", _py(exc="ZeroDivisionError: division by zero")).key == a.key  # message wording
    headerless = "\n".join(_py().split("\n")[1:])  # same trace, logged without the announcing line
    assert signature("p", headerless).key == a.key
    assert signature("p", _py(func="unit_price")).key != a.key  # raised from another function: not the same key
    other_caller = _py().replace(", in checkout", ", in refund")
    assert signature("p", other_caller).key == a.key  # same faulty line through another caller: same issue
    assert signature("p", _py(exc="KeyError: 'sku'")).key != a.key  # another exception in that function: another issue
    assert signature("other", _py()).key != a.key  # per project


def test_java_root_cause_and_app_frames():
    s = signature("p", JAVA)
    assert s.exception == "NullPointerException"
    assert s.frames[0] == "PricingService.java:com.example.orders.PricingService.total"


def test_near_duplicates():
    a = signature("p", _py()).to_json()
    same_exc_other_func = signature("p", _py(func="unit_price")).to_json()
    other_exc_same_func = signature("p", _py(exc="KeyError: 'sku'")).to_json()
    assert near(a, same_exc_other_func), "same exception from another function: ask the judge"
    assert not near(a, other_exc_same_func), "different exception: a different issue, no judge"
    assert not near(a, a)
    assert not near(a, signature("p", "2026-10-26 ERROR plain message without a trace").to_json())


class FakeJudge:
    label = "fake"

    def __init__(self, same: bool) -> None:
        self.same, self.calls = same, 0

    def same_issue(self, new, existing):
        self.calls += 1
        return SameIssue(self.same, 0.9, "same faulty division" if self.same else "different key")


def _tickets(tmp_path: Path, judge=None):
    cfg = Config(projects=[ProjectConfig(id="p", repo=".", auto_fix=False)])
    store = Store(tmp_path / "db.sqlite")
    t = Tickets(cfg, store)
    t.judge = judge
    return store, t


def _err(t: Tickets, store: Store, text: str, fp: str) -> None:
    store.touch_fp("p", fp, text, text, time.time())
    t.on_error(LogEvent("p", "s", time.time(), text, "error"), fp, Decision("error", "rule", 0.95, kind="code"), 1)


def _wait_status(store: Store, tid: int, not_status: str = "grouping") -> dict:
    for _ in range(100):
        tk = store.ticket(tid)
        if tk["status"] != not_status:
            return tk
        time.sleep(0.05)
    return store.ticket(tid)


def test_same_signature_new_template_joins_the_ticket(tmp_path: Path):
    store, t = _tickets(tmp_path)
    _err(t, store, _py(), "fp1")
    _err(t, store, "\n".join(_py(line=19).split("\n")[1:]), "fp2")  # different text, same issue
    assert len(store.tickets()) == 1
    tk = store.tickets()[0]
    assert tk["occurrences"] == 2
    assert any(e["kind"] == "grouped" for e in store.ticket_events(tk["id"]))


def test_near_duplicate_merged_when_the_judge_says_same(tmp_path: Path):
    judge = FakeJudge(same=True)
    store, t = _tickets(tmp_path, judge)
    _err(t, store, _py(), "fp1")
    _err(t, store, _py(func="unit_price"), "fp2")
    new = [x for x in store.tickets() if x["fingerprint"] == "fp2"][0]
    tk = _wait_status(store, new["id"])
    assert judge.calls == 1
    assert tk["status"] == "merged" and tk["duplicate_of"] == 1
    assert store.ticket(1)["occurrences"] == 2
    assert store.get_fp("p", "fp2")["ticket_id"] == 1  # future occurrences go to #1


def test_near_duplicate_kept_when_the_judge_says_different(tmp_path: Path):
    judge = FakeJudge(same=False)
    store, t = _tickets(tmp_path, judge)
    _err(t, store, _py(), "fp1")
    _err(t, store, _py(func="conversion_rate"), "fp2")
    new = [x for x in store.tickets() if x["fingerprint"] == "fp2"][0]
    assert _wait_status(store, new["id"])["status"] == "new" and judge.calls == 1


def test_different_exception_in_same_function_is_a_new_ticket_without_the_judge(tmp_path: Path):
    judge = FakeJudge(same=True)
    store, t = _tickets(tmp_path, judge)
    _err(t, store, _py(), "fp1")
    _err(t, store, _py(exc="KeyError: 'sku'"), "fp2")
    assert len([x for x in store.tickets() if x["status"] == "new"]) == 2 and judge.calls == 0


def test_regroup_folds_existing_duplicates(tmp_path: Path):
    store, t = _tickets(tmp_path)
    now = time.time()
    for fp, text in (("a", _py()), ("b", "\n".join(_py(line=21).split("\n")[1:]))):
        store.create_ticket(project="p", fingerprint=fp, title=fp, status="new", first_seen=now, last_seen=now, sample=text)
        store.touch_fp("p", fp, text, text, now)
        store.set_fp_ticket("p", fp, store.tickets()[0]["id"])
    assert t.regroup() == 1
    statuses = sorted(x["status"] for x in store.tickets())
    assert statuses == ["merged", "new"]


def test_regroup_matches_a_trace_that_lost_its_exception_line(tmp_path: Path):
    store, t = _tickets(tmp_path)
    now = time.time()
    truncated = "\n".join(_py().split("\n")[:-1])  # the old assembler dropped the exception line
    for fp, text in (("old", truncated), ("new", _py())):
        store.create_ticket(project="p", fingerprint=fp, title=fp, status="new", first_seen=now, last_seen=now, sample=text)
    assert t.regroup() == 1
    kept = [x for x in store.tickets() if x["status"] == "new"]
    assert [x["fingerprint"] for x in kept] == ["new"], "the ticket with the complete trace is kept"
