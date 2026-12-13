"""An agent's connectors (the MCP servers in its ``mcp.json``), the same on every coding agent.

The agent's ``mcp.json`` is the one source. Each provider hands its servers to its CLI in
that CLI's own way (Claude Code ``--mcp-config``, Codex ``-c mcp_servers…``, Copilot
``--additional-mcp-config``, Pi an extension that registers them), and the same rules hold
everywhere:

- only the servers the agent's tools allow are started (``mcp__<server>`` allows all of a
  server's tools, ``mcp__<server>__<tool>`` one of them; ``bypass`` allows every server);
- a tool the agent is not allowed is not callable, whatever the server says about it;
- the CLI's own MCP servers (its user config, built-in ones) are kept out of the session;
- credentials stay ``${VAR}`` references, filled in from ``engine/.env`` through the
  session's environment, which forwards exactly the variables the servers reference.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_ONLY_VAR = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")


@dataclass
class Grant:
    """One server the session may use, and which of its tools."""

    name: str
    config: dict[str, Any]
    tools: list[str] | None  # None = every tool the server offers
    denied: list[str]


def load(path: str | None) -> dict[str, dict[str, Any]]:
    """The servers of an ``mcp.json`` (``{"mcpServers": {...}}``); empty when there is none."""
    if not path or not Path(path).is_file():
        return {}
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    servers = data.get("mcpServers", data) if isinstance(data, dict) else {}
    return {str(k): v for k, v in servers.items() if isinstance(v, dict)}


def _mcp_rules(names: list[str]) -> dict[str, list[str] | None]:
    """``mcp__x`` / ``mcp__x__*`` / ``mcp__x__tool`` → the tools named per server (None = all of them)."""
    out: dict[str, list[str] | None] = {}
    for t in names:
        name = t.split("(", 1)[0].strip()
        if not name.startswith("mcp__"):
            continue
        parts = name.split("__", 2)
        server = parts[1] if len(parts) > 1 else ""
        tool = parts[2] if len(parts) > 2 else ""
        if not server:
            continue
        if not tool or tool == "*":
            out[server] = None
        elif out.get(server, []) is not None:
            out.setdefault(server, [])
            out[server].append(tool)  # type: ignore[union-attr]
    return out


def grants(path: str | None, allowed_tools: list[str], disallowed_tools: list[str], permission_mode: str) -> list[Grant]:
    """The servers of the agent's ``mcp.json`` this session may use, with their tools."""
    servers = load(path)
    if not servers:
        return []
    denied: dict[str, list[str]] = {}
    for server, tools in _mcp_rules(disallowed_tools).items():
        denied[server] = ["*"] if tools is None else tools
    if permission_mode == "bypass":
        allowed: dict[str, list[str] | None] = {name: None for name in servers}
    else:
        allowed = _mcp_rules(allowed_tools)
    out = []
    for name, cfg in servers.items():
        if name not in allowed or denied.get(name) == ["*"]:
            continue
        out.append(Grant(name=name, config=cfg, tools=allowed[name], denied=denied.get(name, [])))
    return out


def referenced_vars(path: str | None) -> set[str]:
    """Every ``${VAR}`` an ``mcp.json`` references."""
    if not path or not Path(path).is_file():
        return set()
    return set(_VAR.findall(Path(path).read_text(encoding="utf-8", errors="replace")))


def env_for(path: str | None) -> dict[str, str]:
    """The connector variables to forward to the session: exactly those the servers use."""
    return {v: os.environ[v] for v in sorted(referenced_vars(path)) if os.environ.get(v)}


def only_var(value: Any) -> str | None:
    """``"${NAME}"`` → ``NAME``; anything else → None."""
    m = _ONLY_VAR.match(str(value).strip())
    return m.group(1) if m else None


def expand(value: str, env: dict[str, str] | None = None) -> str:
    src = env if env is not None else os.environ
    return _VAR.sub(lambda m: src.get(m.group(1), ""), value)


def expand_config(cfg: dict[str, Any], env: dict[str, str] | None = None) -> dict[str, Any]:
    def walk(v: Any) -> Any:
        if isinstance(v, str):
            return expand(v, env)
        if isinstance(v, list):
            return [walk(x) for x in v]
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items()}
        return v

    return walk(cfg)


def is_http(cfg: dict[str, Any]) -> bool:
    return bool(cfg.get("url")) or str(cfg.get("type", "")).lower() in ("http", "streamable-http", "sse")


# --------------------------------------------------------------------------- tool discovery


def list_tools(cfg: dict[str, Any], *, env: dict[str, str] | None = None, timeout_s: float = 30.0) -> list[str]:
    """The tool names a server offers, asked over MCP once (initialize → tools/list).

    Needed where a CLI cannot be held to some of a server's tools by allowing them: the
    rest are then named and excluded. Raises on failure: the caller refuses the session
    rather than run it unrestricted."""
    cfg = expand_config(cfg, {**os.environ, **(env or {})})
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "swarm-studio", "version": "1"}}}
    listing = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
    if is_http(cfg):
        return _http_tools(cfg, init, listing, timeout_s)
    return _stdio_tools(cfg, init, listing, env, timeout_s)


def _stdio_tools(cfg: dict[str, Any], init: dict, listing: dict, env: dict[str, str] | None, timeout_s: float) -> list[str]:
    child_env = {**os.environ, **(env or {}), **{str(k): str(v) for k, v in (cfg.get("env") or {}).items()}}
    proc = subprocess.Popen(
        [str(cfg["command"]), *[str(a) for a in cfg.get("args") or []]], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace", env=child_env, cwd=cfg.get("cwd") or None,
    )
    result: dict[str, Any] = {}

    def talk() -> None:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(json.dumps(init) + "\n")
        proc.stdin.flush()
        for line in proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == 1:
                proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
                proc.stdin.write(json.dumps(listing) + "\n")
                proc.stdin.flush()
            elif msg.get("id") == 2:
                result.update(msg)
                return

    t = threading.Thread(target=talk, daemon=True)
    t.start()
    t.join(timeout_s)
    try:
        proc.kill()
    except OSError:
        pass
    if "result" not in result:
        raise RuntimeError(f"the server did not list its tools within {int(timeout_s)}s")
    return [str(x.get("name")) for x in result["result"].get("tools") or [] if x.get("name")]


def _http_tools(cfg: dict[str, Any], init: dict, listing: dict, timeout_s: float) -> list[str]:
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               **{str(k): str(v) for k, v in (cfg.get("headers") or {}).items()}}

    def post(body: dict, extra: dict[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
        req = urllib.request.Request(str(cfg["url"]), data=json.dumps(body).encode("utf-8"), headers={**headers, **extra}, method="POST")
        with urllib.request.urlopen(req, timeout=timeout_s) as r:
            raw = r.read().decode("utf-8", errors="replace")
            got = {k.lower(): v for k, v in r.headers.items()}
        if "text/event-stream" in got.get("content-type", ""):
            data = [ln[5:].strip() for ln in raw.splitlines() if ln.startswith("data:")]
            msgs = [json.loads(d) for d in data if d]
            msg = next((m for m in msgs if m.get("id") == body.get("id")), msgs[-1] if msgs else {})
        else:
            msg = json.loads(raw or "{}")
        return msg, got

    _, got = post(init, {})
    session = {"Mcp-Session-Id": got["mcp-session-id"]} if got.get("mcp-session-id") else {}
    try:
        post({"jsonrpc": "2.0", "method": "notifications/initialized"}, session)
    except (urllib.error.URLError, ValueError):
        pass  # a notification needs no answer
    msg, _ = post(listing, session)
    if "result" not in msg:
        raise RuntimeError(f"the server did not list its tools: {msg.get('error') or msg}")
    return [str(x.get("name")) for x in msg["result"].get("tools") or [] if x.get("name")]


# --------------------------------------------------------------------------- the CLIs' own servers


def user_servers(path: Path) -> set[str]:
    """Server names in a CLI's own MCP config (JSON ``mcpServers``), to keep out of a session."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    servers = data.get("mcpServers", {}) if isinstance(data, dict) else {}
    return {str(k) for k in servers} if isinstance(servers, dict) else set()
