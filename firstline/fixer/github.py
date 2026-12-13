"""GitHub REST calls the system makes on the fixer's behalf: open a PR, read its state.

There is deliberately no merge here. The token lives in the server's environment
only; agent sessions run with a whitelisted environment that does not include it.
"""

from __future__ import annotations

from typing import Any

import httpx

API = "https://api.github.com"


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "firstline"}


def create_pr(slug: str, token: str, *, head: str, base: str, title: str, body: str, draft: bool) -> str:
    with httpx.Client(timeout=30) as c:
        r = c.post(f"{API}/repos/{slug}/pulls", headers=_headers(token),
                   json={"title": title, "head": head, "base": base, "body": body, "draft": draft})
        if r.status_code == 422 and "already exists" in r.text:
            owner = slug.split("/")[0]
            r2 = c.get(f"{API}/repos/{slug}/pulls", headers=_headers(token),
                       params={"head": f"{owner}:{head}", "state": "open"})
            r2.raise_for_status()
            prs = r2.json()
            if prs:
                c.patch(f"{API}/repos/{slug}/pulls/{prs[0]['number']}", headers=_headers(token),
                        json={"title": title, "body": body})
                return str(prs[0]["html_url"])
        r.raise_for_status()
        return str(r.json()["html_url"])


def pr_state(pr_url: str, token: str) -> dict[str, Any] | None:
    """{'state': open|closed, 'merged': bool} for a PR's html URL, or None if it cannot be read."""
    parts = pr_url.rstrip("/").split("/")
    if len(parts) < 4 or parts[-2] != "pull":
        return None
    slug, number = f"{parts[-4]}/{parts[-3]}", parts[-1]
    try:
        r = httpx.get(f"{API}/repos/{slug}/pulls/{number}", headers=_headers(token), timeout=20)
        r.raise_for_status()
        d = r.json()
        return {"state": d.get("state"), "merged": bool(d.get("merged"))}
    except httpx.HTTPError:
        return None
