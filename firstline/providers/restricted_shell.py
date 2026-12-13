"""A shell that runs only some commands, as an MCP server (stdio).

For a coding agent that cannot hold its own shell to particular commands (Codex: its
sandbox limits where a command writes, not which command runs), the engine turns the
CLI's shell off and gives the session this one instead. It runs a command only when it
starts with an allowed prefix (``Bash(swarm:*)`` → ``swarm``) and holds nothing chained,
piped, substituted or redirected, the same rule ``pi_guard.ts`` applies on Pi.

Usage: ``python restricted_shell.py <prefix> [<prefix> ...]``; the working directory and
the environment are the session's.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys

TOOL = "run"


def chained(command: str) -> bool:
    """Shell operators outside quotes: anything that could run a second command or write a file."""
    quote = None
    for i, c in enumerate(command):
        nxt = command[i + 1] if i + 1 < len(command) else ""
        if quote:
            if c == quote:
                quote = None
            elif quote == '"' and (c == "`" or (c == "$" and nxt == "(")):
                return True
            continue
        if c in "'\"":
            quote = c
        elif c in ";&|<>`\n\r" or (c == "$" and nxt == "("):
            return True
    return False


def allowed(command: str, prefixes: list[str]) -> bool:
    command = command.strip()
    return any(command == p or command.startswith(p + " ") for p in prefixes) and not chained(command)


def run(command: str, prefixes: list[str], timeout_s: float = 600) -> tuple[bool, str]:
    if not allowed(command, prefixes):
        return False, ("Permission denied: this shell runs only " + ", ".join(f"`{p} …`" for p in prefixes)
                       + ", one command at a time (nothing chained, piped or redirected).")
    try:
        argv = shlex.split(command, posix=True)
    except ValueError as exc:
        return False, f"could not read the command: {exc}"
    exe = shutil.which(argv[0]) or argv[0]
    try:
        p = subprocess.run([exe, *argv[1:]], capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout_s, check=False, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"could not run it: {exc}"
    out = (p.stdout or "") + (("\n" + p.stderr) if p.stderr else "")
    return p.returncode == 0, (out.strip() or "(no output)") + ("" if p.returncode == 0 else f"\n(exit code {p.returncode})")


def main(prefixes: list[str]) -> None:
    desc = ("Run a shell command in the working directory. Only " + ", ".join(f"`{p} …`" for p in prefixes)
            + " commands are allowed, one at a time.")
    for line in sys.stdin:
        try:
            req = json.loads(line)
        except ValueError:
            continue
        mid, method = req.get("id"), req.get("method")
        if mid is None:
            continue  # a notification
        if method == "initialize":
            result = {"protocolVersion": req.get("params", {}).get("protocolVersion", "2025-06-18"),
                      "capabilities": {"tools": {}}, "serverInfo": {"name": "swarm-shell", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [{"name": TOOL, "description": desc, "inputSchema": {
                "type": "object", "properties": {"command": {"type": "string", "description": "The command line"}}, "required": ["command"]}}]}
        elif method == "tools/call" and req.get("params", {}).get("name") == TOOL:
            ok, text = run(str(req["params"].get("arguments", {}).get("command", "")), prefixes)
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
    main([a for a in sys.argv[1:] if a.strip()] or ["swarm"])
