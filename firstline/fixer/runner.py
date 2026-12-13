"""The fixer: picks queued tickets off the board and turns each into a reviewable PR.

Per ticket, on a worker thread:

1. prepare the repo (clone or fetch) and a fresh worktree on ``firstline/T<id>-…``;
2. prime: make or refresh the codebase map (``prime.py``);
3. run the fix session — any coding-agent CLI from ``firstline.providers`` — confined to
   the worktree, told never to commit, push or merge;
4. the *system* commits the change, pushes the branch and opens the PR with the
   agent's report as its body. Nobody merges but you.

The agent's every step streams to the dashboard as it happens. On a subscription
a usage limit is a pause, not a failure: the ticket goes back in the queue and the
fixer waits before trying again.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from pathlib import Path
from typing import Any

from firstline.config import Config
from firstline.db import Store
from firstline.events import bus
from firstline.fixer import git, github
from firstline.fixer.prime import Primer
from firstline.fixer.prompts import FIX, INFRA_GUIDANCE, PR_BODY
from firstline.providers import AgentRequest, StreamMessage, get_provider
from firstline.providers.base import brief
from firstline.memory import ProjectMemory
from firstline.tickets import Tickets

_LIMIT = re.compile(r"usage limit|rate.?limit|limit reached|limit will reset|resets? at|quota|allowance|premium requests?", re.IGNORECASE)
_LIMIT_PAUSE_S = 15 * 60
_FIX_TOOLS = ["Read", "Edit", "Write", "MultiEdit", "Glob", "Grep", "Bash", "TodoWrite"]
_FORBIDDEN = [
    "Bash(git commit:*)", "Bash(git push:*)", "Bash(git merge:*)", "Bash(git rebase:*)", "Bash(git reset:*)",
    "Bash(git checkout:*)", "Bash(git switch:*)", "Bash(git branch:*)", "Bash(git remote:*)", "Bash(git config:*)",
    "Bash(gh:*)", "WebFetch", "WebSearch",
]


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40] or "fix"


class Fixer:
    def __init__(self, cfg: Config, store: Store, tickets: Tickets, memory: ProjectMemory | None = None) -> None:
        self.cfg = cfg
        self.store = store
        self.tickets = tickets
        self.memory = memory or ProjectMemory(cfg, store)
        self.primer = Primer(cfg)
        self._wake = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._running: dict[int, threading.Event] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self._bg: set[asyncio.Task[None]] = set()
        self.paused_until = 0.0
        tickets.on_queued = self.wake
        tickets.on_cancel = self.cancel

    # -- lifecycle ------------------------------------------------------------------

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._tasks += [asyncio.create_task(self._schedule()), asyncio.create_task(self._watch_prs())]
        self.wake()

    async def stop(self) -> None:
        for ev in self._running.values():
            ev.set()
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def wake(self) -> None:
        if self._loop and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._wake.set)

    def cancel(self, ticket_id: int) -> None:
        ev = self._running.get(ticket_id)
        if ev:
            ev.set()

    def status(self) -> dict[str, Any]:
        return {"running": sorted(self._running), "max_concurrent": self.cfg.fixer.max_concurrent,
                "paused_until": self.paused_until if self.paused_until > time.time() else None,
                "provider": self.cfg.fixer.provider, "model": self.cfg.fixer.model or "default"}

    async def _schedule(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=30)
            except TimeoutError:
                pass
            self._wake.clear()
            if time.time() < self.paused_until:
                continue
            for t in self.store.tickets_with_status("queued"):
                if len(self._running) >= self.cfg.fixer.max_concurrent:
                    break
                if t["id"] in self._running:
                    continue
                cancel = threading.Event()
                self._running[t["id"]] = cancel
                task = asyncio.create_task(self._run(t["id"], cancel))
                self._bg.add(task)
                task.add_done_callback(self._bg.discard)

    async def _run(self, ticket_id: int, cancel: threading.Event) -> None:
        try:
            await asyncio.to_thread(self._work, ticket_id, cancel)
        except Exception as exc:  # noqa: BLE001
            self.tickets.set_status(ticket_id, "needs_human", f"The fixer crashed: {exc}", error=str(exc)[:2000])
        finally:
            self._running.pop(ticket_id, None)
            bus.publish("fixer", self.status())
            self.wake()

    # -- one ticket (worker thread) -------------------------------------------------------

    def _work(self, ticket_id: int, cancel: threading.Event) -> None:
        t = self.store.ticket(ticket_id)
        if not t or t["status"] != "queued":
            return
        project = self.cfg.project(t["project"])
        if project is None:
            self.tickets.set_status(ticket_id, "needs_human", f"Project {t['project']!r} is not configured.")
            return
        attempt = len(list((self.cfg.workspace_dir / "runs" / f"T{ticket_id}").glob("attempt-*"))) + 1
        run_dir = self.cfg.workspace_dir / "runs" / f"T{ticket_id}" / f"attempt-{attempt}"
        run_dir.mkdir(parents=True, exist_ok=True)
        stream = (run_dir / "stream.jsonl").open("a", encoding="utf-8")
        phase = {"name": "prime"}

        def log(text: str) -> None:
            self.tickets.event(ticket_id, "fixer", text)
            emit({"kind": "system", "text": text})

        def emit(msg: dict[str, Any]) -> None:
            msg = {"ticket_id": ticket_id, "phase": phase["name"], "ts": time.time(), **msg}
            stream.write(json.dumps(msg, default=str) + "\n")
            stream.flush()
            bus.publish("agent", msg)

        def on_message(m: StreamMessage) -> None:
            if m.kind in ("raw", "system"):  # CLI bookkeeping; our own status lines go through log()
                return
            emit({"kind": m.kind, "text": (m.text or "")[:4000], "tool": m.tool,
                  "input": brief(m.input, 400) if m.input is not None else None,
                  "output": (m.output or "")[:1500], "is_error": m.is_error})

        self.tickets.set_status(ticket_id, "priming", f"Fixer started (attempt {attempt}).")
        bus.publish("fixer", self.status())
        repo_local = None if git.is_url(project.repo) else self.cfg.path(project.repo)
        wt = self.cfg.workspace_dir / "worktrees" / project.id / f"T{ticket_id}"
        branch = f"firstline/T{ticket_id}-{_slug(t['title'])}"
        repo: Path | None = None
        keep_branch = False
        cost = 0.0
        try:
            repo = git.ensure_repo(project.repo, self.cfg.workspace_dir / "repos" / project.id, repo_local)
            base = git.base_ref(repo, project.base_branch)
            base_sha = git.sha(repo, base)
            git.worktree_add(repo, wt, branch, base_sha)
            log(f"Worktree ready on branch {branch} from {base} ({base_sha[:10]}).")

            map_dir, sha_of_map, c = self.primer.ensure(project, repo, wt, base_sha, run_dir, on_message, log, cancel)
            cost += c
            if cancel.is_set():
                return
            prime = self.primer.pack(project, repo, wt, map_dir, sha_of_map, base_sha)
            (run_dir / "prime.md").write_text(prime, encoding="utf-8")

            phase["name"] = "fix"
            self.tickets.set_status(ticket_id, "fixing", "Primed. Diagnosing and fixing.")
            report_path, result_path = run_dir / "report.md", run_dir / "result.json"
            samples = self.store.logs_for_fingerprint(t["project"], t["fingerprint"], limit=3)
            more = "\n".join(f"```\n{s['text'][:3000]}\n```" for s in samples[1:3] if s["text"] != t["sample"])
            prompt = FIX.format(
                ticket_id=ticket_id, title=t["title"], project_name=project.name, project_id=project.id,
                kind=t["kind"], severity=t["severity"], occurrences=t["occurrences"],
                first_seen=time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t["first_seen"])),
                last_seen=time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t["last_seen"])),
                reason=t.get("reason") or "-", sample=t["sample"][:12000],
                kind_guidance=INFRA_GUIDANCE if t["kind"] == "infra" else "",
                more_samples=f"\n## Other occurrences\n{more}\n" if more else "",
                workdir=wt, branch=branch, base=base, test_command=project.test_command or "(none configured — find it)",
                prime=prime, report_path=report_path.as_posix(), result_path=result_path.as_posix(),
                memory=self.memory.context(project.id, exclude_ticket=ticket_id),
                memory_dir=self.memory.dir(project.id).as_posix(),
            )
            provider = get_provider(project.provider or self.cfg.fixer.provider)
            req = AgentRequest(
                prompt=prompt, model=project.model or self.cfg.fixer.model, working_dir=str(wt),
                output_file=str(run_dir / "fix.jsonl"), timeout_s=self.cfg.fixer.timeout_min * 60,
                permission_mode="default", allowed_tools=_FIX_TOOLS, disallowed_tools=_FORBIDDEN,
                # The run dir for its report; the memory dir so it can read earlier tickets' histories.
                writable_dirs=[str(run_dir), str(self.memory.ensure(project.id))],
            )
            resp = provider.run(req, on_message=on_message, cancel=cancel)
            cost += resp.usage.cost_usd
            if cancel.is_set():
                log("Cancelled.")
                return
            if not resp.success and _LIMIT.search(resp.output or ""):
                self.paused_until = time.time() + _LIMIT_PAUSE_S
                self.tickets.set_status(ticket_id, "queued",
                                        f"Coding agent hit a usage limit; retrying in {_LIMIT_PAUSE_S // 60} min. "
                                        f"({resp.output[:200]})", cost_usd=t["cost_usd"] + cost)
                return

            result = _read_json(result_path) or {}
            report = report_path.read_text(encoding="utf-8", errors="replace") if report_path.exists() else ""
            if not report:
                report = f"## Summary\n(The agent wrote no report. Its final message:)\n\n{resp.output}"
            status = result.get("status") or ("fixed" if resp.success else "needs_human")
            if not resp.success:
                result.setdefault("summary", f"Agent session failed: {resp.output[:300]}")
                status = "needs_human"

            # Only a fix is committed; an agent that decided against changing the code leaves nothing behind.
            sha = git.commit_all(wt, f"fix: {t['title'][:60]} (firstline #{ticket_id})\n\n{result.get('summary', '')}",
                                 self.cfg.fixer.git_name, self.cfg.fixer.git_email) if status == "fixed" else None
            diff = git.diff(wt, base_sha) if sha else ""
            (run_dir / "diff.patch").write_text(diff, encoding="utf-8")
            result.update({"run_dir": run_dir.as_posix(), "attempt": attempt, "commit": sha,
                           "diff_stat": git.diff_stat(wt, base_sha) if sha else "", "provider": provider.id,
                           "base": base, "base_sha": base_sha})
            fields: dict[str, Any] = {"report": report, "result": json.dumps(result), "cost_usd": t["cost_usd"] + cost}

            if status == "fixed" and sha:
                keep_branch = True
                fields["branch"] = branch
                assert repo is not None
                pr_url, note = self._publish(repo, project.base_branch, branch, t, report, result)
                fields["pr_url"] = pr_url
                self.tickets.set_status(ticket_id, "review", note, **fields)
            elif status == "fixed":
                self.tickets.set_status(ticket_id, "needs_human",
                                        "The agent reported a fix but changed no files.", **fields)
            elif status in ("no_code_change", "not_a_bug"):
                # The agent read the code and decided a code change is not the answer.
                self.tickets.set_status(ticket_id, "no_fix",
                                        f"No code change: {result.get('summary', '')}", **fields)
            else:
                self.tickets.set_status(ticket_id, "needs_human",
                                        f"Fixer finished without a change: {status}. {result.get('summary', '')}",
                                        **fields)
        except git.GitError as exc:
            self.tickets.set_status(ticket_id, "needs_human", f"Git problem: {exc}", error=str(exc)[:2000],
                                    cost_usd=t["cost_usd"] + cost)
        finally:
            stream.close()
            if repo is not None:
                git.worktree_remove(repo, wt)  # a fix's branch keeps the work
                if not keep_branch:  # nothing committed: leave no empty branch behind
                    git.git(repo, "branch", "-D", branch, check=False)

    def _publish(self, repo: Path, base_branch: str, branch: str, t: dict[str, Any], report: str,
                 result: dict[str, Any]) -> tuple[str | None, str]:
        """Push the branch and open the PR. Returns (PR url, note for the timeline)."""
        slug = git.github_slug(git.remote_url(repo))
        if not slug:
            return None, (f"Fix committed on local branch `{branch}` (the repo has no GitHub remote). "
                          "Review it with `git diff " + f"{base_branch}...{branch}`.")
        if not self.cfg.github.push:
            return None, f"Fix committed on local branch `{branch}`; pushing is disabled in the config."
        token = self.cfg.github.token()
        try:
            git.push(repo, branch, token)
        except git.GitError as exc:
            return None, f"Fix committed on `{branch}` but the push failed: {exc}"
        if not token:
            return (f"https://github.com/{slug}/compare/{base_branch}...{branch}?expand=1",
                    f"Branch `{branch}` pushed. Set {self.cfg.github.token_env} to have PRs opened automatically; "
                    "the link opens the PR form.")
        body = PR_BODY.format(ticket_id=t["id"], title=t["title"], project_id=t["project"],
                              occurrences=t["occurrences"], confidence=result.get("confidence", "?"),
                              report=report, sample=t["sample"][:6000])
        try:
            url = github.create_pr(slug, token, head=branch, base=base_branch,
                                   title=f"fix: {t['title'][:80]} (#{t['id']})", body=body, draft=self.cfg.github.draft)
        except Exception as exc:  # noqa: BLE001
            return None, f"Branch `{branch}` pushed but opening the PR failed: {exc}"
        return url, f"Pull request opened: {url}"

    # -- keep the board in sync with GitHub -------------------------------------------------

    async def _watch_prs(self) -> None:
        while True:
            await asyncio.sleep(90)
            token = self.cfg.github.token()
            if not token:
                continue
            for t in self.store.tickets_with_status("review"):
                url = t.get("pr_url") or ""
                if "/pull/" not in url:
                    continue
                st = await asyncio.to_thread(github.pr_state, url, token)
                if not st or st["state"] != "closed":
                    continue
                if st["merged"]:
                    self.tickets.set_status(t["id"], "done", "PR merged by a developer.")
                else:
                    self.tickets.set_status(t["id"], "needs_human", "PR closed without merging.")


def _read_json(p: Path) -> dict[str, Any] | None:
    if not p.exists():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        return d if isinstance(d, dict) else None
    except json.JSONDecodeError:
        return None
