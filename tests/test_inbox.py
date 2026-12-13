"""Inbox + project memory + talking to the agent, with the fake CLI."""

import threading
import time
from pathlib import Path

from firstline.chat import ChatAgent
from firstline.inbox import Inbox
from firstline.memory import ProjectMemory
from tests.test_fixer import _setup, _ticket


def _wire(tmp_path: Path):
    cfg, store, tickets, fixer = _setup(tmp_path)
    memory, inbox = ProjectMemory(cfg, store), Inbox(cfg, store)
    tickets.hooks += [memory.on_ticket, inbox.on_ticket]
    fixer.memory = memory
    return cfg, store, tickets, fixer, memory, ChatAgent(cfg, store, memory)


def _wait(cond, timeout=30.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.1)
    return False


def test_fix_lands_in_the_inbox_and_in_memory_and_the_agent_answers(tmp_path: Path):
    cfg, store, tickets, fixer, memory, chat = _wire(tmp_path)
    tid = _ticket(store)
    fixer._work(tid, threading.Event())

    th = store.thread_for_ticket(tid)
    assert th and th["unread"] == 1 and th["kind"] == "fix_ready"
    entry = store.entries(th["id"])[-1]
    assert "Root cause" in entry["body"] and "firstline/T" in entry["body"]  # local branch named
    assert "Might also happen elsewhere" in entry["body"]

    mem = memory.dir("sample-shop")
    assert "Orders can reach checkout with an empty cart (#1)" in (mem / "MEMORY.md").read_text()
    assert (mem / "tickets" / f"T{tid}.diff").read_text().count("if units == 0") == 1
    assert f"T{tid} [review" in (mem / "INDEX.md").read_text()

    # The next fix is primed with what the first one learned (fake_agent asserts the section exists).
    tid2 = _ticket(store)
    fixer._work(tid2, threading.Event())
    assert (mem / "MEMORY.md").read_text().count("Orders can reach checkout with an empty cart") == 1, "no duplicates"

    chat.ask(th["id"], "What exactly did you change, and can this happen elsewhere?")
    assert _wait(lambda: store.thread(th["id"])["busy"] == 0)
    reply = store.entries(th["id"])[-1]
    assert reply["role"] == "agent" and "guards units == 0" in reply["body"], reply
    assert "developer confirmed empty carts" in (mem / "tickets" / f"T{tid}.md").read_text()


def _infra_error(tickets):
    from firstline.triage.fingerprint import LogEvent
    from firstline.triage.rules import Decision

    ev = LogEvent("sample-shop", "s", time.time(), "ERROR payment gateway timed out\nTraceback ...\nGatewayTimeout: x", "error")
    tickets.on_error(ev, "fp-infra", Decision("error", "rule", 0.95, kind="infra", title="GatewayTimeout in charge",
                                              reason="python trace: GatewayTimeout — known infra exception"), 1)


def test_infra_error_goes_to_the_fixer_which_decides_against_a_code_change(tmp_path: Path):
    cfg, store, tickets, fixer, memory, chat = _wire(tmp_path)
    _infra_error(tickets)
    t = store.tickets()[0]
    assert t["status"] == "queued", "the fixer decides, not the classifier"
    assert store.thread_for_ticket(t["id"]) is None, "no message until the agent has looked at the code"

    fixer._work(t["id"], threading.Event())
    t = store.ticket(t["id"])
    assert t["status"] == "no_fix" and not t["branch"]
    repo = cfg.workspace_dir / "demo-repos" / "sample-shop"
    import subprocess
    branches = subprocess.run(["git", "branch", "--list", "firstline/*"], cwd=repo, capture_output=True, text=True).stdout
    assert branches.strip() == "", "nothing is committed when no code change is made"
    entry = store.entries(store.thread_for_ticket(t["id"])["id"])[-1]
    assert entry["kind"] == "not_fixing" and "the agent checked the code" in entry["title"]
    assert "What operations should do" in entry["body"] and "gateway status page" in entry["body"]


def test_with_investigation_off_infra_errors_are_only_reported(tmp_path: Path):
    cfg, store, tickets, fixer, memory, chat = _wire(tmp_path)
    cfg.fixer.investigate_infra = False
    _infra_error(tickets)
    t = store.tickets()[0]
    assert t["status"] == "new"
    entry = store.entries(store.thread_for_ticket(t["id"])["id"])[-1]
    assert entry["kind"] == "not_fixing"
    assert "Why no fix was attempted" in entry["body"] and "known infra exception" in entry["body"]
