"""The server: wires ingest → triage → board → fixer together and serves the dashboard.

One process, one event loop. The dashboard connects over a WebSocket, gets a
snapshot, then every event as it happens (batched every 150 ms so a busy log
stream does not become one frame per line).
"""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from firstline import providers
from firstline.providers import procs
from firstline.config import Config
from firstline.db import Store
from firstline.events import bus
from firstline.fixer.runner import Fixer
from firstline.chat import ChatAgent
from firstline.inbox import Inbox
from firstline.ingest import Ingest
from firstline.memory import ProjectMemory
from firstline.tickets import Tickets
from firstline.triage.judge import make_judge
from firstline.triage.model import TriageModel
from firstline.triage.pipeline import Triage
from firstline.triage.rules import load_packs

WEB = Path(__file__).parent / "web"


class System:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        ws = cfg.workspace_dir
        ws.mkdir(parents=True, exist_ok=True)
        providers.load_custom(cfg.root)  # firstline/providers.yaml-style custom CLIs next to the config
        providers.withhold(cfg.github.token())  # the system pushes with it; no agent session ever sees it
        self.store = Store(ws / "firstline.db")
        self.tickets = Tickets(cfg, self.store)
        self.model = TriageModel(ws / "model" / "triage.npz")
        load_packs([cfg.path(p) for p in cfg.triage.rule_packs])
        self.triage = Triage(cfg, self.store, self.model, make_judge(cfg.triage.judge, ws / "judge"), self.tickets)
        self.tickets.judge = self.triage.judge  # also answers "is this the same issue as #N?"
        self.ingest = Ingest(cfg, self.triage.submit)
        self.memory = ProjectMemory(cfg, self.store)
        self.inbox = Inbox(cfg, self.store)
        self.tickets.hooks += [self.memory.on_ticket, self.inbox.on_ticket]
        self.fixer = Fixer(cfg, self.store, self.tickets, self.memory)
        self.chat = ChatAgent(cfg, self.store, self.memory)
        self._backfill()
        self.tickets.regroup()
        self.tickets.queue_uninvestigated()
        self.demo: Any = None
        self.started = time.time()
        self._tasks: list[asyncio.Task[None]] = []

    def _backfill(self) -> None:
        """Tickets from before the inbox and memory existed get their threads and memory files."""
        for t in reversed(self.store.tickets()):
            if self.store.thread_for_ticket(t["id"]) is None:
                for status in ("created", t["status"]):
                    self.inbox.on_ticket(t, status, None)
            if not (self.memory.dir(t["project"]) / "tickets" / f"T{t['id']}.md").exists():
                self.memory.on_ticket(t, t["status"], None)

    async def start(self) -> None:
        bus.bind(asyncio.get_running_loop())
        if self.cfg.demo.enabled:
            from firstline.demo.generator import DemoTraffic

            self.demo = DemoTraffic(self.cfg.workspace_dir, self.cfg.demo.rate)
            self._tasks.append(asyncio.create_task(self.demo.run()))
        self.triage.start()
        self.ingest.start()
        self.fixer.start()
        self._tasks.append(asyncio.create_task(self._stats_loop()))

    async def stop(self) -> None:
        if self.demo:
            self.demo.running = False
        for t in self._tasks:
            t.cancel()
        await self.fixer.stop()
        self.chat.stop()
        await self.ingest.stop()
        await self.triage.stop()
        procs.stop_all()

    async def _stats_loop(self) -> None:
        while True:
            await asyncio.sleep(2)
            bus.publish("stats", self.stats())

    def stats(self) -> dict[str, Any]:
        c = self.store.counters()
        by_status: dict[str, int] = {}
        for t in self.store.tickets():
            by_status[t["status"]] = by_status.get(t["status"], 0) + 1
        lines = c.get("lines", 0)
        decided_without_judge = sum(c.get(f"tier.{k}", 0) for k in ("cache", "rule", "model"))
        return {
            "uptime_s": int(time.time() - self.started), "counters": c, "tickets": by_status,
            "lines": lines, "saved_pct": round(100 * decided_without_judge / lines, 1) if lines else None,
            "triage": self.triage.stats(), "fixer": self.fixer.status(),
        }

    def snapshot(self) -> dict[str, Any]:
        return {
            "tickets": self.store.tickets(), "logs": self.store.recent_logs(250), "fingerprints": self.store.recent_fps(60),
            "stats": self.stats(), "sources": self.ingest.sources, "agents": self._live_agents(),
            "unread": self.store.unread_count(),
            "projects": [{"id": p.id, "name": p.name, "repo": p.repo, "base_branch": p.base_branch,
                          "auto_fix": self.cfg.auto_fix(p)} for p in self.cfg.projects],
            "config": {"judge": self.triage.stats()["judge_label"], "fixer_provider": self.cfg.fixer.provider,
                       "chat_provider": self.cfg.chat.provider or self.cfg.fixer.provider,
                       "judge_provider": self.cfg.triage.judge.provider if self.cfg.triage.judge.type == "cli" else self.cfg.triage.judge.type,
                       "fixer_model": self.cfg.fixer.model or "default", "demo": self.cfg.demo.enabled,
                       "github_token": bool(self.cfg.github.token()),
                       "investigate_infra": self.cfg.fixer.investigate_infra},
        }


    def _live_agents(self) -> dict[int, list[dict[str, Any]]]:
        """The recent stream of each running fix, so a freshly opened dashboard is not blank."""
        out: dict[int, list[dict[str, Any]]] = {}
        for tid in self.fixer.status()["running"]:
            runs = sorted((self.cfg.workspace_dir / "runs" / f"T{tid}").glob("attempt-*"),
                          key=lambda p: int(p.name.split("-")[1]))
            f = runs[-1] / "stream.jsonl" if runs else None
            if f and f.exists():
                lines = f.read_text(encoding="utf-8", errors="replace").splitlines()[-200:]
                out[tid] = [json.loads(x) for x in lines if x.startswith("{")]
        return out


def create_app(cfg: Config) -> FastAPI:
    system = System(cfg)

    @asynccontextmanager
    async def lifespan(_: FastAPI):  # type: ignore[no-untyped-def]
        await system.start()
        try:
            yield
        finally:
            await system.stop()

    app = FastAPI(title="firstline", lifespan=lifespan)
    app.state.system = system
    app.mount("/static", StaticFiles(directory=WEB), name="static")

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(WEB / "index.html")

    # -- ingest ---------------------------------------------------------------------------

    @app.post("/api/ingest")
    async def ingest(request: Request, project: str | None = None, source: str | None = None) -> dict[str, Any]:
        """JSON ``{"project": "...", "source": "...", "lines": ["...", ...]}`` (or ``"line"``), or a
        text/plain body of newline-separated lines with ``?project=&source=``."""
        ctype = request.headers.get("content-type", "")
        if "json" in ctype:
            body = await request.json()
            if isinstance(body, list):
                body = {"lines": body}
            project = body.get("project") or project
            source = body.get("source") or source
            lines = body.get("lines") or ([body["line"]] if body.get("line") else [])
            lines = [json.dumps(x) if isinstance(x, dict) else str(x) for x in lines]
        else:
            lines = (await request.body()).decode("utf-8", "replace").splitlines()
        if not project or cfg.project(project) is None:
            raise HTTPException(400, f"unknown project {project!r}; configured: {[p.id for p in cfg.projects]}")
        await system.ingest.push(project, source or "http", lines)
        return {"accepted": len(lines)}

    # -- board ----------------------------------------------------------------------------

    @app.get("/api/tickets")
    async def tickets() -> list[dict[str, Any]]:
        return system.store.tickets()

    @app.get("/api/tickets/{tid}")
    async def ticket(tid: int) -> dict[str, Any]:
        t = system.store.ticket(tid)
        if not t:
            raise HTTPException(404)
        runs = cfg.workspace_dir / "runs" / f"T{tid}"
        attempts = sorted((int(p.name.split("-")[1]) for p in runs.glob("attempt-*")), reverse=True) if runs.exists() else []
        return {"ticket": t, "events": system.store.ticket_events(tid), "attempts": attempts,
                "logs": system.store.logs_for_fingerprint(t["project"], t["fingerprint"], 8)}

    def _attempt_file(tid: int, attempt: int | None, name: str) -> Path:
        runs = cfg.workspace_dir / "runs" / f"T{tid}"
        if attempt is None:
            found = sorted(runs.glob("attempt-*"), key=lambda p: int(p.name.split("-")[1]))
            if not found:
                raise HTTPException(404)
            return found[-1] / name
        return runs / f"attempt-{attempt}" / name

    @app.get("/api/tickets/{tid}/stream")
    async def ticket_stream(tid: int, attempt: int | None = None) -> list[dict[str, Any]]:
        f = _attempt_file(tid, attempt, "stream.jsonl")
        if not f.exists():
            return []
        out = []
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines()[-1500:]:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out

    @app.get("/api/tickets/{tid}/diff", response_class=PlainTextResponse)
    async def ticket_diff(tid: int, attempt: int | None = None) -> str:
        f = _attempt_file(tid, attempt, "diff.patch")
        return f.read_text(encoding="utf-8", errors="replace") if f.exists() else ""

    @app.post("/api/tickets/{tid}/action")
    async def ticket_action(tid: int, body: dict[str, Any]) -> dict[str, Any]:
        try:
            return system.tickets.act(tid, str(body.get("action")))
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/triage/correct")
    async def correct(body: dict[str, Any]) -> dict[str, Any]:
        verdict = body.get("verdict")
        if verdict not in ("ok", "warning", "error"):
            raise HTTPException(400, "verdict must be ok, warning or error")
        row = system.triage.correct(str(body.get("project")), str(body.get("fp")), verdict, body.get("kind") or "code")
        if row is None:
            raise HTTPException(404, "unknown fingerprint")
        return row

    # -- inbox ----------------------------------------------------------------------------

    @app.get("/api/inbox")
    async def inbox(archived: bool = False) -> dict[str, Any]:
        return {"threads": system.store.threads(archived), "unread": system.store.unread_count()}

    @app.get("/api/inbox/{thread_id}")
    async def inbox_thread(thread_id: int) -> dict[str, Any]:
        th = system.store.thread(thread_id)
        if not th:
            raise HTTPException(404)
        return {"thread": th, "entries": system.store.entries(thread_id)}

    @app.post("/api/inbox/{thread_id}/state")
    async def inbox_state(thread_id: int, body: dict[str, Any]) -> dict[str, Any]:
        """``{"unread": bool}`` and/or ``{"archived": bool}``."""
        if not system.store.thread(thread_id):
            raise HTTPException(404)
        f = {k: int(bool(body[k])) for k in ("unread", "archived") if k in body}
        if f:
            system.store.update_thread(thread_id, **f)
        th = system.store.thread(thread_id)
        bus.publish("inbox", {"thread": th, "entry": None, "unread": system.store.unread_count()})
        return th or {}

    @app.post("/api/inbox/{thread_id}/messages")
    async def inbox_message(thread_id: int, body: dict[str, Any]) -> dict[str, Any]:
        try:
            return system.chat.ask(thread_id, str(body.get("text") or ""))
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/memory/{project}")
    async def memory(project: str) -> dict[str, str]:
        if cfg.project(project) is None:
            raise HTTPException(404)
        return system.memory.files(project)

    @app.get("/api/stats")
    async def stats() -> dict[str, Any]:
        return system.stats()

    @app.get("/api/providers")
    async def provider_list() -> list[dict[str, Any]]:
        return await asyncio.to_thread(providers.list_providers)

    # -- live -----------------------------------------------------------------------------

    @app.websocket("/ws")
    async def ws(socket: WebSocket) -> None:
        await socket.accept()
        q = bus.subscribe()
        try:
            await socket.send_text(json.dumps({"type": "snapshot", "data": system.snapshot()}, default=str))
            while True:
                first = await q.get()
                batch = [first]
                await asyncio.sleep(0.15)
                while not q.empty() and len(batch) < 2000:
                    batch.append(q.get_nowait())
                await socket.send_text(json.dumps({"type": "batch", "events": batch}, default=str))
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            bus.unsubscribe(q)

    return app
