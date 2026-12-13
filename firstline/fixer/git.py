"""Git plumbing for the fixer: clones, worktrees, commits, pushes.

The system, not the agent, does every git operation that leaves the worktree:
the agent edits files; this module commits them, pushes the branch and nothing
else. Nothing here can merge.
"""

from __future__ import annotations

import base64
import re
import shutil
import subprocess
from pathlib import Path


class GitError(RuntimeError):
    pass


def git(cwd: Path, *args: str, check: bool = True, timeout: int = 600, extra: list[str] | None = None) -> str:
    proc = subprocess.run(
        ["git", *(extra or []), *args], cwd=str(cwd), capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=timeout, check=False,
    )
    if check and proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed in {cwd}:\n{(proc.stderr or proc.stdout).strip()}")
    return proc.stdout.strip()


def is_url(repo: str) -> bool:
    return "://" in repo or repo.startswith("git@")


def ensure_repo(repo: str, clone_dir: Path, local: Path | None) -> Path:
    """The local clone to work from: an existing path, or a clone kept in the workspace."""
    if not is_url(repo):
        assert local is not None
        if not (local / ".git").exists() and git(local, "rev-parse", "--is-inside-work-tree", check=False) != "true":
            raise GitError(f"{local} is not a git repository")
        if remote_url(local):
            git(local, "fetch", "--quiet", "origin", check=False)
        return local
    if (clone_dir / ".git").exists():
        git(clone_dir, "fetch", "--quiet", "--prune", "origin")
        return clone_dir
    clone_dir.parent.mkdir(parents=True, exist_ok=True)
    git(clone_dir.parent, "clone", "--quiet", repo, clone_dir.name, timeout=1800)
    return clone_dir


def remote_url(repo: Path) -> str | None:
    return git(repo, "remote", "get-url", "origin", check=False) or None


def github_slug(url: str | None) -> str | None:
    if not url:
        return None
    m = re.search(r"github\.com[:/]([^/]+)/([^/\s]+?)(?:\.git)?/?$", url)
    return f"{m.group(1)}/{m.group(2)}" if m else None


def base_ref(repo: Path, branch: str) -> str:
    for ref in (f"origin/{branch}", branch):
        if git(repo, "rev-parse", "--verify", "--quiet", ref, check=False):
            return ref
    raise GitError(f"base branch {branch!r} not found in {repo}")


def sha(repo: Path, ref: str = "HEAD") -> str:
    return git(repo, "rev-parse", ref)


def changed_files(repo: Path, a: str, b: str) -> list[str]:
    out = git(repo, "diff", "--name-only", f"{a}..{b}", check=False)
    return [x for x in out.splitlines() if x.strip()]


def worktree_add(repo: Path, path: Path, branch: str, base: str) -> None:
    if path.exists():
        worktree_remove(repo, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "branch", "-D", branch, check=False)  # a leftover from an interrupted attempt
    git(repo, "worktree", "add", "--quiet", "-b", branch, str(path), base)


def worktree_remove(repo: Path, path: Path) -> None:
    git(repo, "worktree", "remove", "--force", str(path), check=False)
    git(repo, "worktree", "prune", check=False)
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)


def commit_all(path: Path, message: str, name: str, email: str) -> str | None:
    git(path, "add", "-A")
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=str(path), check=False).returncode == 0:
        return None
    git(path, "-c", f"user.name={name}", "-c", f"user.email={email}", "commit", "--quiet", "--no-verify", "-m", message)
    return sha(path)


def diff_stat(path: Path, base: str) -> str:
    return git(path, "diff", "--stat", f"{base}...HEAD", check=False)


def diff(path: Path, base: str, max_chars: int = 60_000) -> str:
    d = git(path, "diff", f"{base}...HEAD", check=False)
    return d if len(d) <= max_chars else d[:max_chars] + "\n… (diff truncated)"


def push(repo: Path, branch: str, token: str) -> None:
    """Push one branch to origin. With a token, it is sent as an HTTP header for this
    command only — never written to the repo's config or the agent's environment."""
    extra: list[str] = []
    url = remote_url(repo) or ""
    if token and url.startswith("https://"):
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        extra = ["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}"]
    git(repo, "push", "--quiet", "--force-with-lease", "origin", f"{branch}:{branch}", extra=extra, timeout=600)
