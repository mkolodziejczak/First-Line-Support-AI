"""What an agent may do, worked out once from its tools, for the coding agents that need it spelled out.

Claude Code and Copilot CLI take the tool list as it is. Pi (``pi_guard.ts``) and Codex
(its shell turned off, ``restricted_shell.py`` in its place) are given these rules, so an
agent can do the same things whichever coding agent runs it.
"""

from __future__ import annotations

import re
from typing import Literal

Shell = Literal["any", "none", "prefixes"]


def has_web(tools: list[str], permission_mode: str) -> bool:
    """May the agent use the web (search or fetch)?"""
    return permission_mode == "bypass" or any(t.split("(", 1)[0].strip() in ("WebSearch", "WebFetch") for t in tools)


def web_wanted(tools: list[str], permission_mode: str) -> list[str]:
    """The web tools an agent has: "fetch" (WebFetch), "search" (WebSearch); all of them in bypass."""
    if permission_mode == "plan":
        return []
    names = {t.split("(", 1)[0].strip() for t in tools}
    out = []
    if permission_mode == "bypass" or "WebFetch" in names:
        out.append("fetch")
    if permission_mode == "bypass" or "WebSearch" in names:
        out.append("search")
    return out


WEB_SERVER = "swarm_web"  # web_tools.py; its tools are fetch and search
WEB_SEARCH_ENV = ("FIRSTLINE_WEB_SEARCH_KEY", "FIRSTLINE_WEB_SEARCH_PROVIDER", "FIRSTLINE_WEB_SEARCH_API_URL")


def web_server(tools: list[str]) -> dict:
    """The MCP server entry for web_tools.py offering these tools (``${VAR}``s for the search key)."""
    import sys
    from pathlib import Path

    return {"command": sys.executable, "args": [str(Path(__file__).with_name("web_tools.py")), *tools],
            "env": {v: "${" + v + "}" for v in WEB_SEARCH_ENV}}


def web_search_env() -> dict[str, str]:
    import os

    return {v: os.environ[v] for v in WEB_SEARCH_ENV if os.environ.get(v)}


def no_search_notice(label: str) -> str:
    return (f"{label} has no web search of its own, and none is set up: this agent's WebSearch is not available. "
            "Set FIRSTLINE_WEB_SEARCH_KEY (Brave or Tavily) in engine/.env to give it one.")


def shell_rule(tools: list[str], permission_mode: str) -> tuple[Shell, list[str]]:
    """The shell an agent gets: any command, none, or only commands with these prefixes."""
    if permission_mode == "bypass":
        return "any", []
    if permission_mode == "plan":
        return "none", []
    shells = [t.strip() for t in tools if t.split("(", 1)[0].strip() == "Bash"]
    if not shells:
        return "none", []
    if "Bash" in shells:
        return "any", []
    prefixes = [m.group(1).strip() for t in shells if (m := re.match(r"^Bash\((.+?)(?::\*)?\)$", t))]
    return ("prefixes", prefixes) if prefixes else ("none", [])


def denied_commands(disallowed: list[str]) -> list[list[str]]:
    """The shell commands an agent must never run, as word lists: ``Bash(git push:*)`` → ``["git", "push"]``."""
    out = []
    for t in disallowed:
        m = re.match(r"^\s*Bash\((.+?)(?::\*)?\)\s*$", t)
        if m and m.group(1).split():
            out.append(m.group(1).split())
    return out
