"""End to end through the fixer with a fake coding-agent CLI: ticket → worktree → explore
map → fix session → system commit on a branch → ticket in review with the report."""

import subprocess
import sys
import threading
import time
from pathlib import Path

import yaml

from firstline import providers
from firstline.config import load
from firstline.db import Store
from firstline.demo.generator import init_repos
from firstline.fixer.runner import Fixer
from firstline.tickets import Tickets

HERE = Path(__file__).parent


def _setup(tmp_path: Path):
    (tmp_path / "providers.yaml").write_text(yaml.safe_dump({"providers": {"fake": {
        "binary": sys.executable, "argv": ["{binary}", str(HERE / "fake_agent.py")], "prompt_delivery": "stdin",
        "parser": "text"}}}))
    (tmp_path / "firstline.yaml").write_text(yaml.safe_dump({
        "workspace": "ws", "fixer": {"provider": "fake"},
        "projects": [{"id": "sample-shop", "repo": "ws/demo-repos/sample-shop", "test_command": "true"}],
    }))
    cfg = load(tmp_path / "firstline.yaml")
    providers.load_custom(tmp_path)
    init_repos(cfg.workspace_dir)
    store = Store(cfg.workspace_dir / "db.sqlite")
    tickets = Tickets(cfg, store)
    return cfg, store, tickets, Fixer(cfg, store, tickets)


def _ticket(store: Store) -> int:
    now = time.time()
    return store.create_ticket(project="sample-shop", fingerprint="abc", title="ZeroDivisionError in pricing",
                               status="queued", first_seen=now, last_seen=now, sample="ZeroDivisionError: ...")


def test_fix_lands_on_a_branch_in_review(tmp_path: Path):
    cfg, store, tickets, fixer = _setup(tmp_path)
    tid = _ticket(store)
    fixer._work(tid, threading.Event())

    t = store.ticket(tid)
    assert t["status"] == "review", store.ticket_events(tid)
    assert t["branch"].startswith(f"firstline/T{tid}-")
    assert "Guarded the empty-cart division" in t["report"]
    assert t["result"]["files_changed"] == ["shop/pricing.py"]

    repo = cfg.workspace_dir / "demo-repos" / "sample-shop"
    diff = subprocess.run(["git", "diff", f"main...{t['branch']}"], cwd=repo, capture_output=True, text=True).stdout
    assert "if units == 0" in diff
    main_src = (repo / "shop" / "pricing.py").read_text()
    assert "if units == 0" not in main_src, "main must be untouched — nothing is merged"
    assert not (cfg.workspace_dir / "worktrees" / "sample-shop" / f"T{tid}").exists()
    assert (cfg.workspace_dir / "explored" / "sample-shop" / "REPO_MAP.md").exists()

    # A second ticket reuses the fresh map instead of exploring again.
    tid2 = _ticket(store)
    fixer._work(tid2, threading.Event())
    texts = [e["text"] for e in store.ticket_events(tid2)]
    assert any("map is fresh" in x for x in texts), texts
