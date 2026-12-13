"""Reading files without a shell, as an MCP server (stdio).

Claude Code, Copilot CLI and Pi read, search and list files with tools of their own. Codex
does it through its shell, so a Codex agent whose shell the engine turns off (read-only
agents, the editors' assistant) could edit files but not read them. This server gives it
the same three tools the others have:

- ``read(path, offset, limit)``: a text file, with line numbers;
- ``glob(pattern, path)``: the files matching a pattern;
- ``grep(pattern, path, glob)``: the lines matching a regular expression.

Reading only: nothing here writes. Relative paths are taken from the working directory.

Usage: ``python file_tools.py [read] [glob] [grep]``: the tools to offer.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

MAX_LINES = 2000
MAX_HITS = 400
_SKIP = {".git", "node_modules", "__pycache__", ".venv"}


def _path(p: str) -> Path:
    q = Path(os.path.expandvars(os.path.expanduser(p.strip() or ".")))
    return q if q.is_absolute() else Path.cwd() / q


def read(path: str, offset: int = 1, limit: int = MAX_LINES) -> tuple[bool, str]:
    p = _path(path)
    if not p.is_file():
        return False, f"no such file: {p}"
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return False, f"could not read {p}: {exc}"
    start = max(1, int(offset or 1))
    end = min(len(lines), start - 1 + max(1, min(int(limit or MAX_LINES), MAX_LINES)))
    body = "\n".join(f"{i:>6}\t{lines[i - 1]}" for i in range(start, end + 1))
    more = f"\n… {len(lines) - end} more lines (read again with offset={end + 1})" if end < len(lines) else ""
    return True, (body or "(empty file)") + more


def _files(root: Path, pattern: str):
    for p in sorted(root.glob(pattern)):
        if p.is_file() and not any(part in _SKIP for part in p.relative_to(root).parts):
            yield p


def glob(pattern: str, path: str = "") -> tuple[bool, str]:
    root = _path(path)
    if not root.is_dir():
        return False, f"no such folder: {root}"
    hits = [str(p.relative_to(root)).replace("\\", "/") for p in _files(root, pattern or "**/*")]
    if not hits:
        return True, "(no files match)"
    return True, "\n".join(hits[:MAX_HITS]) + (f"\n… and {len(hits) - MAX_HITS} more" if len(hits) > MAX_HITS else "")


def grep(pattern: str, path: str = "", glob_pattern: str = "**/*") -> tuple[bool, str]:
    try:
        rx = re.compile(pattern)
    except re.error as exc:
        return False, f"not a regular expression: {exc}"
    root = _path(path)
    files = [root] if root.is_file() else list(_files(root, glob_pattern or "**/*")) if root.is_dir() else []
    if not files:
        return False, f"nothing to search at {root}"
    out: list[str] = []
    for f in files:
        try:
            text = f.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue  # binary or unreadable
        name = str(f.relative_to(root)).replace("\\", "/") if f != root else f.name
        for i, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                out.append(f"{name}:{i}: {line[:300]}")
                if len(out) >= MAX_HITS:
                    return True, "\n".join(out) + "\n… (more matches; narrow the search)"
    return True, "\n".join(out) or "(no matches)"


_TOOLS = {
    "read": {"description": "Read a text file (with line numbers). Relative paths are from the working directory.",
             "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}, "offset": {"type": "integer", "description": "first line, from 1"},
                                                               "limit": {"type": "integer", "description": f"lines to read, at most {MAX_LINES}"}}, "required": ["path"]}},
    "glob": {"description": "List the files matching a glob pattern, e.g. **/*.yaml, under a folder (default: the working directory).",
             "inputSchema": {"type": "object", "properties": {"pattern": {"type": "string"}, "path": {"type": "string"}}, "required": ["pattern"]}},
    "grep": {"description": "Search files for a regular expression; returns file:line: text. Optionally limit the files with a glob.",
             "inputSchema": {"type": "object", "properties": {"pattern": {"type": "string"}, "path": {"type": "string"}, "glob": {"type": "string"}}, "required": ["pattern"]}},
}


def call(name: str, args: dict) -> tuple[bool, str]:
    if name == "read":
        return read(str(args.get("path", "")), args.get("offset") or 1, args.get("limit") or MAX_LINES)
    if name == "glob":
        return glob(str(args.get("pattern", "")), str(args.get("path", "")))
    return grep(str(args.get("pattern", "")), str(args.get("path", "")), str(args.get("glob", "") or "**/*"))


def main(offered: list[str]) -> None:
    tools = [t for t in offered if t in _TOOLS] or list(_TOOLS)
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
                      "capabilities": {"tools": {}}, "serverInfo": {"name": "swarm-files", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [{"name": t, **_TOOLS[t], "annotations": {"readOnlyHint": True}} for t in tools]}
        elif method == "tools/call" and req.get("params", {}).get("name") in tools:
            ok, text = call(req["params"]["name"], req["params"].get("arguments", {}) or {})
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
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    main(sys.argv[1:])
