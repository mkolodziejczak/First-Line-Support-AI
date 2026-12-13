"""The demo: two small apps with real bugs, driven by simulated traffic.

``init_repos`` copies the sample apps into the workspace as git repos (``main``
branch, one commit) — they stand in for your projects' GitHub repos. The
generator then *runs their actual code* with random requests and logs what
happens to files the ingest tails, the way a real service would:

- ``sample-shop`` (plain-text logs): an empty-cart checkout divides by zero in
  analytics; digital-only orders crash computing shipping; the payment gateway
  times out now and then (an infra problem, not a code bug).
- ``inventory-svc`` (JSON logs): some suppliers send quantities like ``"25 pcs"``
  and the restock parser chokes.

Tracebacks therefore point at real files and lines in the repos the fixer works
on. Merge a fix into a demo repo's ``main`` and the generator reloads the code:
that error stops appearing.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import random
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path
from typing import Any

TEMPLATES = Path(__file__).parent / "repos"
DEMO_PROJECTS = {"sample-shop": "shop", "inventory-svc": "inventory"}


def init_repos(workspace: Path, force: bool = False) -> dict[str, Path]:
    out: dict[str, Path] = {}
    for name in DEMO_PROJECTS:
        dst = workspace / "demo-repos" / name
        out[name] = dst
        if (dst / ".git").exists() and not force:
            continue
        if dst.exists():
            shutil.rmtree(dst, ignore_errors=True)
        shutil.copytree(TEMPLATES / name, dst, ignore=shutil.ignore_patterns("__pycache__"))
        (dst / ".gitignore").write_text("__pycache__/\n*.pyc\n", encoding="utf-8")
        run = lambda *a: subprocess.run(["git", *a], cwd=dst, check=True, capture_output=True)  # noqa: E731
        run("init", "-q", "-b", "main")
        run("add", "-A")
        run("-c", "user.name=demo", "-c", "user.email=demo@example.com", "commit", "-q", "-m", "Initial commit")
    (workspace / "demo-logs").mkdir(parents=True, exist_ok=True)
    return out


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        d = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(record.created)) + f".{int(record.msecs):03d}Z",
             "level": record.levelname.lower(), "logger": record.name, "message": record.getMessage(),
             "service": "inventory-svc"}
        if record.exc_info:
            d["exception"] = self.formatException(record.exc_info)
        return json.dumps(d)


def _logger(name: str, path: Path, json_format: bool) -> logging.Logger:
    lg = logging.getLogger(name)
    lg.handlers.clear()
    lg.setLevel(logging.DEBUG)
    lg.propagate = False
    h = logging.FileHandler(path, encoding="utf-8")
    h.setFormatter(_JsonFormatter() if json_format else
                   logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
    lg.addHandler(h)
    return lg


class DemoTraffic:
    def __init__(self, workspace: Path, rate: float) -> None:
        self.workspace = workspace
        self.rate = max(0.2, rate)
        self.repos = init_repos(workspace)
        logs = workspace / "demo-logs"
        self.shop_log = _logger("shop", logs / "sample-shop.log", json_format=False)
        self.inv_log = _logger("inventory", logs / "inventory-svc.log", json_format=True)
        self._heads: dict[str, str] = {}
        self._mods: dict[str, dict[str, Any]] = {}
        self._order = 4800
        self.running = True

    # -- code loading: always what is on each demo repo's main ---------------------------

    def _head(self, repo: Path) -> str:
        r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=False)
        return r.stdout.strip()

    def _load(self, project: str) -> dict[str, Any]:
        repo, pkg = self.repos[project], DEMO_PROJECTS[project]
        head = self._head(repo)
        if self._heads.get(project) == head and project in self._mods:
            return self._mods[project]
        for m in [m for m in sys.modules if m == pkg or m.startswith(pkg + ".")]:
            del sys.modules[m]
        if str(repo) not in sys.path:
            sys.path.insert(0, str(repo))
        importlib.invalidate_caches()
        if pkg == "shop":
            mods = {k: importlib.import_module(f"shop.{k}") for k in ("models", "checkout")}
        else:
            mods = {k: importlib.import_module(f"inventory.{k}") for k in ("stock", "restock")}
        if project in self._heads:
            (self.shop_log if pkg == "shop" else self.inv_log).info("deploy: reloaded code at %s", head[:10])
        self._heads[project], self._mods[project] = head, mods
        return mods

    # -- traffic ---------------------------------------------------------------------------

    def _shop(self) -> None:
        m = self._load("sample-shop")
        models, checkout = m["models"], m["checkout"]
        lg = self.shop_log
        r = random.random()
        if r < 0.45:
            path = random.choice(["/products", "/products/A-100", "/cart", "/", "/search?q=mug"])
            ms = random.randint(4, 90)
            lg.info('GET %s 200 %dms ip=10.0.%d.%d', path, ms, random.randint(0, 9), random.randint(2, 250))
            return
        if r < 0.52:
            lg.warning("slow request GET /search took %dms (threshold 800ms)", random.randint(900, 2600))
            return
        if r < 0.56:
            lg.debug("cache hit ratio=%.2f", random.random())
            return
        if r < 0.59:
            lg.warning("retrying inventory call attempt=%d after 503", random.randint(1, 3))
            return
        self._order += 1
        kind = random.random()
        Item, Order = models.Item, models.Order  # type: ignore[attr-defined]
        addr = {"street": "Długa 5", "city": "Kraków", "country": random.choice(["PL", "DE", "US", "FR"])}
        if kind < 0.07:
            order = Order(self._order, f"cust{random.randint(1, 999)}", [], addr)  # emptied cart
        elif kind < 0.16:
            order = Order(self._order, f"cust{random.randint(1, 999)}", [Item("EBOOK-7", 1299, 1, True)], None)
        else:
            order = Order(self._order, f"cust{random.randint(1, 999)}",
                          [Item(random.choice(["A-100", "B-200", "D-400"]), random.randint(500, 9000),
                                random.randint(1, 3))], addr, coupon_pct=random.choice([0, 0, 10, 15]))
        try:
            checkout.checkout(order)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            lg.exception("checkout failed for order %s", order.id)

    def _inventory(self) -> None:
        m = self._load("inventory-svc")
        stock, restock = m["stock"], m["restock"]
        lg = self.inv_log
        r = random.random()
        if r < 0.6:
            stock.reserve(random.choice(["A-100", "B-200", "C-300", "D-400"]), random.randint(1, 4))  # type: ignore[attr-defined]
            return
        if r < 0.7:
            lg.info("healthcheck ok db_latency_ms=%d", random.randint(1, 20))
            return
        supplier = random.choice(["acme", "globex", "initech"])
        feed = [{"sku": random.choice(["A-100", "B-200", "C-300"]), "qty": str(random.randint(5, 50))}
                for _ in range(random.randint(1, 4))]
        if supplier == "globex" and random.random() < 0.5:
            feed.append({"sku": "B-200", "qty": f"{random.randint(5, 50)} pcs"})
        try:
            restock.apply_feed(supplier, feed)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            lg.exception("restock feed from %s rejected", supplier)

    async def run(self) -> None:
        while self.running:
            try:
                (self._shop if random.random() < 0.65 else self._inventory)()
            except Exception:  # noqa: BLE001 — the demo must never take the server down
                traceback.print_exc()
            await asyncio.sleep(random.expovariate(self.rate))
