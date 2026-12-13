"""Priming: give the fixer a map of the codebase before it reads a single file.

Modelled on AIFramework's Explore + /prime: a tiered map (REPO_MAP.md, then
ARCHITECTURE.md, then source) stamped with the commit it describes. The map is
made once per project and kept fresh by SHA:

- no map → an explore session makes one;
- map behind HEAD by a few files → an incremental session updates it;
- map far behind → explored again from scratch;
- a project can point ``explored_dir`` at an existing Explore output (for example
  one made by AIFramework's multi-agent explore) and that is used as-is, with the
  files changed since it was made listed for the fixer.

The fixer's prompt gets the map plus the project's own guidance files, so the
session starts oriented instead of spending its first turns on discovery.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from pathlib import Path

from firstline.config import Config, ProjectConfig
from firstline.fixer import git
from firstline.fixer.prompts import EXPLORE, EXPLORE_INCREMENTAL
from firstline.providers import AgentRequest, StreamMessage, get_provider

_META = re.compile(r"explore-meta:\s*sha=([0-9a-fA-F]+)")
_GUIDANCE = ("CLAUDE.md", "AGENTS.md", ".claude/project.md", "README.md", "README.rst", "CONTRIBUTING.md")
_MAP_CHARS = 14_000
_ARCH_CHARS = 12_000

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock(project_id: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(project_id, threading.Lock())


def map_sha(map_dir: Path) -> str | None:
    f = map_dir / "REPO_MAP.md"
    if not f.exists():
        return None
    m = _META.search(f.read_text(encoding="utf-8", errors="replace")[:500])
    return m.group(1) if m else None


EXPLORE_TOOLS = ["Read", "Glob", "Grep", "Write", "Bash(git ls-files:*)", "Bash(git log:*)", "Bash(wc:*)"]


class Primer:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

    def map_dir(self, project: ProjectConfig) -> Path:
        if project.explored_dir:
            return self.cfg.path(project.explored_dir)
        return self.cfg.workspace_dir / "explored" / project.id

    def ensure(
        self, project: ProjectConfig, repo: Path, worktree: Path, base_sha: str, run_dir: Path,
        on_message: Callable[[StreamMessage], None], log: Callable[[str], None], cancel: threading.Event,
    ) -> tuple[Path, str | None, float]:
        """Make sure a usable map exists. Returns (map dir, sha it describes, cost in USD)."""
        out = self.map_dir(project)
        with _lock(project.id):
            have = map_sha(out)
            if project.explored_dir:
                if have is None:
                    log(f"explored_dir {out} has no REPO_MAP.md with explore-meta; continuing without a map")
                else:
                    log(f"Using the existing Explore map in {out} (made at {have[:10]}).")
                return out, have, 0.0
            if have == base_sha:
                log(f"Codebase map is fresh ({base_sha[:10]}).")
                return out, have, 0.0
            incremental = ""
            if have:
                known = bool(git.git(repo, "rev-parse", "--verify", "--quiet", f"{have}^{{commit}}", check=False))
                changed = git.changed_files(repo, have, base_sha) if known else []
                if known and not changed:
                    log("Codebase map is up to date (no file changes since it was made).")
                    return out, have, 0.0
                if known and len(changed) <= self.cfg.fixer.explore_incremental_max_files:
                    log(f"Codebase map is {len(changed)} file(s) behind: updating it incrementally.")
                    incremental = EXPLORE_INCREMENTAL.format(
                        old_sha=have, changed="\n".join(f"- {c}" for c in changed))
                else:
                    log(f"Codebase map is far behind ({len(changed)} files changed): exploring again.")
            else:
                log("No codebase map yet: exploring the repository (once per project, then kept fresh by SHA).")
            out.mkdir(parents=True, exist_ok=True)
            cost = self._explore(project, worktree, base_sha, out, incremental, run_dir, on_message, cancel)
            # Explore is read-only on the repo; make sure the fix starts from a clean tree regardless.
            git.git(worktree, "reset", "--hard", "--quiet", check=False)
            git.git(worktree, "clean", "-fdq", check=False)
            got = map_sha(out)
            if got != base_sha:
                log("Explore did not produce a complete map; the fixer will work without one.")
            return out, got, cost

    def _explore(self, project: ProjectConfig, worktree: Path, sha: str, out: Path, incremental: str,
                 run_dir: Path, on_message: Callable[[StreamMessage], None], cancel: threading.Event) -> float:
        prompt = EXPLORE.format(
            workdir=worktree, project_name=project.name, project_description=project.description or "(none given)",
            sha=sha, out_dir=out.as_posix(), budget_lines=9600, incremental=incremental,
        )
        provider = get_provider(project.provider or self.cfg.fixer.provider)
        tools = list(EXPLORE_TOOLS)
        if not provider.restricts_shell:  # a CLI that cannot hold the shell to these gets no shell at all
            tools = [t for t in tools if not t.startswith("Bash")]
        req = AgentRequest(
            prompt=prompt, model=project.model or self.cfg.fixer.model, working_dir=str(worktree),
            output_file=str(run_dir / "explore.jsonl"), timeout_s=20 * 60, permission_mode="default",
            allowed_tools=tools, disallowed_tools=["WebFetch", "WebSearch"], writable_dirs=[str(out)],
        )
        resp = provider.run(req, on_message=on_message, cancel=cancel)
        if not resp.success:
            on_message(StreamMessage(kind="system", text=f"Explore session failed: {resp.output[:500]}"))
        return resp.usage.cost_usd

    def pack(self, project: ProjectConfig, repo: Path, worktree: Path, map_dir: Path, sha_of_map: str | None,
             base_sha: str) -> str:
        """The priming section of the fix prompt."""
        parts: list[str] = []
        rm, arch = map_dir / "REPO_MAP.md", map_dir / "ARCHITECTURE.md"
        if rm.exists():
            parts.append("## REPO_MAP.md (tier 0)\n" + _cap(rm.read_text(encoding="utf-8", errors="replace"), _MAP_CHARS))
        if arch.exists():
            parts.append("## ARCHITECTURE.md (tier 1)\n" + _cap(arch.read_text(encoding="utf-8", errors="replace"), _ARCH_CHARS))
        if sha_of_map and sha_of_map != base_sha:
            changed = git.changed_files(repo, sha_of_map, base_sha)
            if changed:
                parts.append("## Changed since the map was made\n" + "\n".join(f"- {c}" for c in changed[:80]))
        partitions = sorted((map_dir / "partitions").glob("*-README.md")) if (map_dir / "partitions").exists() else []
        if partitions:
            parts.append("## Tier 2 docs (read on demand)\n" + "\n".join(f"- {p.as_posix()}" for p in partitions))
        guidance = [g for g in _GUIDANCE if (worktree / g).exists()]
        if guidance:
            parts.append("## Project guidance files — read the relevant ones before editing\n"
                         + "\n".join(f"- {g}" for g in guidance))
        if not parts:
            return "(No map available. Start with `git ls-files` and grep for the frames in the trace.)"
        return "\n\n".join(parts)


def _cap(s: str, n: int) -> str:
    return s if len(s) <= n else s[:n] + "\n… (truncated — read the file for the rest)"
