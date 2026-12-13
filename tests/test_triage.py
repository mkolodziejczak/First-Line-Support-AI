from pathlib import Path

from firstline.config import ProjectConfig
from firstline.ingest import Assembler
from firstline.triage.fingerprint import LogEvent, fingerprint, from_json, parse_level, template
from firstline.triage.judge import _decisions, _json_array
from firstline.triage.model import TriageModel
from firstline.triage.rules import Rules

TRACE = """2026-10-26 12:00:01,123 ERROR [shop.checkout] checkout failed for order 4812
Traceback (most recent call last):
  File "/repo/shop/checkout.py", line 14, in checkout
    avg = pricing.average_item_price_cents(order)
  File "/repo/shop/pricing.py", line 16, in average_item_price_cents
    return total_cents(order) // units
ZeroDivisionError: integer division or modulo by zero"""


def test_assembler_joins_a_python_trace_into_one_event():
    asm = Assembler("p", "s")
    out = []
    for line in (TRACE + "\n2026-10-26 12:00:02,001 INFO [shop] GET / 200 4ms").splitlines():
        out += asm.feed(line, 0.0)
    out += asm.flush()
    assert len(out) == 2
    assert out[0].text == TRACE
    assert out[0].has_trace
    assert out[0].exception() == "ZeroDivisionError: integer division or modulo by zero"


def test_template_masks_variables_but_keeps_identity():
    a = template(TRACE)
    b = template(TRACE.replace("4812", "9001").replace("12:00:01,123", "13:14:15,999"))
    assert a == b
    assert "ZeroDivisionError" in a and "average_item_price_cents" in a
    other = template(TRACE.replace("ZeroDivisionError", "KeyError"))
    assert fingerprint("p", a) != fingerprint("p", other)


def test_level_and_json():
    assert parse_level("2026-10-26 12:00:01 WARNING [x] slow") == "warning"
    assert parse_level("GET / 200") is None
    text, level = from_json('{"level": "error", "message": "boom", "exception": "Traceback...\\nValueError: x"}')
    assert level == "error" and "boom" in text and "ValueError" in text


def test_rules_settle_only_safe_lines():
    rules = Rules(ProjectConfig(id="p", repo=".", ignore_patterns=["healthcheck"]))
    ev = lambda t, lvl: LogEvent("p", "s", 0, t, lvl)  # noqa: E731
    assert rules.decide(ev("GET / 200 4ms", "info")).verdict == "ok"
    assert rules.decide(ev("healthcheck failed", "error")).verdict == "ok"
    assert rules.decide(ev("payment failed", "info")) is None  # trouble word → not settled by rule
    traced = rules.decide(LogEvent("p", "s", 0, TRACE, "error"))  # a known Python trace: settled by rule
    assert traced.verdict == "error" and traced.kind == "code" and traced.tier == "rule"
    assert rules.prior(LogEvent("p", "s", 0, TRACE, "error")).verdict == "error"


def test_model_learns_and_becomes_trusted(tmp_path: Path):
    m = TriageModel(tmp_path / "m.npz")
    err = LogEvent("p", "s", 0, TRACE, "error")
    ok = LogEvent("p", "s", 0, "INFO order 12 placed total=100", "info")
    warn = LogEvent("p", "s", 0, "WARNING slow request took 1200ms", "warning")
    assert not m.trusted(m.predict(err, template(err.text)), 25, 0.9)
    for i in range(12):
        m.learn(err, template(err.text.replace("ZeroDivision", f"Div{i}Zero")), "error", "code")
        m.learn(ok, template(ok.text + f" item{i}"), "ok", None)
        m.learn(warn, template(warn.text + f" route{i}"), "warning", None)
    p = m.predict(err, template(err.text))
    assert p.verdict == "error" and p.kind == "code"
    assert not m.trusted(p, 25, 0.6), "new error templates always go to the judge"
    q = m.predict(warn, template(warn.text + " route99"))
    assert q.verdict == "warning" and m.trusted(q, 25, 0.6)
    m.save()
    assert TriageModel(tmp_path / "m.npz").samples == m.samples


def test_judge_answer_parsing():
    text = 'Here you go:\n```json\n[{"id": "a", "verdict": "error", "kind": "infra", "title": "Gateway timeout", ' \
           '"confidence": 0.9, "reason": "upstream"}, {"id": "b", "verdict": "bogus"}]\n```'
    d = _decisions(_json_array(text))
    assert list(d) == ["a"]
    assert d["a"].kind == "infra" and d["a"].tier == "judge"
