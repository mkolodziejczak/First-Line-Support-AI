"""Web tools, as an MCP server (stdio), for a coding agent that lacks them.

Claude Code has ``WebSearch`` and ``WebFetch``; Codex searches and fetches; Copilot CLI fetches
but cannot search; Pi does neither. This server fills the gap:

- ``fetch(url)``: the page as readable text (HTML reduced to its text), cut at a size a model
  can take. Needs nothing.
- ``search(query)``: web results (title, URL, snippet) from a search service, when one is
  set up: ``FIRSTLINE_WEB_SEARCH_KEY`` in ``engine/.env``, with ``FIRSTLINE_WEB_SEARCH_PROVIDER``
  ``brave`` (the default) or ``tavily``.

Usage: ``python web_tools.py [fetch] [search]``: the tools to offer.
"""

from __future__ import annotations

import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

LIMIT = 60_000  # characters handed to the model
_DROP = re.compile(r"<(script|style|noscript|svg|head)\b.*?</\1>", re.IGNORECASE | re.DOTALL)
_BLOCK = re.compile(r"</?(p|div|br|li|tr|h[1-6]|section|article|header|footer|ul|ol|table)\b[^>]*>", re.IGNORECASE)
_TAG = re.compile(r"<[^>]+>")

ENV_KEY, ENV_PROVIDER, ENV_URL = "FIRSTLINE_WEB_SEARCH_KEY", "FIRSTLINE_WEB_SEARCH_PROVIDER", "FIRSTLINE_WEB_SEARCH_API_URL"
_ENDPOINTS = {"brave": "https://api.search.brave.com/res/v1/web/search", "tavily": "https://api.tavily.com/search"}


def search_configured() -> bool:
    return bool(os.environ.get(ENV_KEY, "").strip())


def readable(raw: str) -> str:
    text = _DROP.sub(" ", raw)
    text = _BLOCK.sub("\n", text)
    text = html.unescape(_TAG.sub(" ", text))
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def fetch(url: str, timeout_s: float = 30) -> tuple[bool, str]:
    if not re.match(r"^https?://", url.strip(), re.IGNORECASE):
        return False, "Give a full http(s) URL."
    req = urllib.request.Request(url.strip(), headers={"User-Agent": "Mozilla/5.0 (Swarm Studio web fetch)", "Accept": "text/html,text/plain,*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as r:
            ctype = r.headers.get("Content-Type", "")
            body = r.read(5_000_000).decode(r.headers.get_content_charset() or "utf-8", errors="replace")
    except (urllib.error.URLError, ValueError, OSError) as exc:
        return False, f"Could not fetch {url}: {exc}"
    text = readable(body) if "html" in ctype or body.lstrip().startswith("<") else body
    if len(text) > LIMIT:
        text = text[:LIMIT] + f"\n\n…(cut at {LIMIT} characters of {len(text)})"
    return True, text or "(the page has no readable text)"


def search(query: str, count: int = 8, timeout_s: float = 30) -> tuple[bool, str]:
    key = os.environ.get(ENV_KEY, "").strip()
    if not key:
        return False, f"No web search is set up ({ENV_KEY} in engine/.env)."
    if not query.strip():
        return False, "Give a query."
    provider = (os.environ.get(ENV_PROVIDER, "") or "brave").strip().lower()
    url = os.environ.get(ENV_URL, "").strip() or _ENDPOINTS.get(provider, "")
    if not url:
        return False, f"Unknown search provider {provider!r}: use brave or tavily."
    try:
        if provider == "tavily":
            req = urllib.request.Request(url, method="POST", headers={"Content-Type": "application/json"},
                                         data=json.dumps({"api_key": key, "query": query, "max_results": count}).encode("utf-8"))
            with urllib.request.urlopen(req, timeout=timeout_s) as r:
                data = json.loads(r.read().decode("utf-8"))
            hits = [(x.get("title"), x.get("url"), x.get("content")) for x in data.get("results") or []]
        else:
            req = urllib.request.Request(f"{url}?{urllib.parse.urlencode({'q': query, 'count': count})}",
                                         headers={"Accept": "application/json", "X-Subscription-Token": key})
            with urllib.request.urlopen(req, timeout=timeout_s) as r:
                data = json.loads(r.read().decode("utf-8"))
            hits = [(x.get("title"), x.get("url"), x.get("description")) for x in (data.get("web") or {}).get("results") or []]
    except (urllib.error.URLError, ValueError, OSError) as exc:
        return False, f"The search failed: {exc}"
    if not hits:
        return True, "(no results)"
    return True, "\n\n".join(f"{i}. {readable(t or '')}\n{u}\n{readable(s or '')}" for i, (t, u, s) in enumerate(hits, 1))


_TOOLS = {
    "fetch": {"description": "Fetch a web page (or any URL) and return it as readable text.",
              "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}},
    "search": {"description": "Search the web; returns titles, URLs and snippets of the top results.",
               "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},
}


def main(offered: list[str]) -> None:
    tools = [t for t in offered if t in _TOOLS] or ["fetch"]
    for line in sys.stdin:
        try:
            req = json.loads(line)
        except ValueError:
            continue
        mid, method = req.get("id"), req.get("method")
        if mid is None:
            continue
        if method == "initialize":
            result = {"protocolVersion": req.get("params", {}).get("protocolVersion", "2025-06-18"),
                      "capabilities": {"tools": {}}, "serverInfo": {"name": "swarm-web", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [{"name": t, **_TOOLS[t], "annotations": {"readOnlyHint": True, "openWorldHint": True}} for t in tools]}
        elif method == "tools/call" and req.get("params", {}).get("name") in tools:
            args = req["params"].get("arguments", {})
            ok, text = fetch(str(args.get("url", ""))) if req["params"]["name"] == "fetch" else search(str(args.get("query", "")))
            result = {"content": [{"type": "text", "text": text}], "isError": not ok}
        elif method == "ping":
            result = {}
        else:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"no method {method}"}}) + "\n")
            sys.stdout.flush()
            continue
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": result}) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main(sys.argv[1:])
