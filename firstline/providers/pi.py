"""Pi coding agent provider — ``pi -p --mode json``.

Pi's headless JSON stream: ``session`` (init, with the session id), ``message_update``
with ``assistantMessageEvent.type == "text_delta"`` (a text delta), ``message_end`` (one
full message), ``tool_execution_start`` / ``tool_execution_end`` (``isError`` on failure),
and ``agent_end`` carrying every message. Models are ``provider/model`` ids. The prompt
goes in a file attached with ``@file``, so a 90k-character prompt never hits the argv limit.

Pi runs every tool call without asking and has no sandbox, so Swarm Studio brings its own
limits, the ones the other coding agents apply themselves: ``pi_guard.ts`` checks each
call against the session's rules (``FIRSTLINE_PI_GUARD``): only the agent's tools, its shell
held to the allowed commands (``Bash(swarm:*)`` → ``swarm …``, nothing chained), and
writes kept to the workspace, its home and the run folder.

Sessions live in the run's folder (``--session-dir``), so a session is resumed by its id
(``--session-id``) with the answer to a question, as on the other coding agents.

Subagents: ``pi_subagent.ts`` gives the session a ``subagent`` tool for the team's roles
(``FIRSTLINE_PI_TEAM``); each role runs as its own ``pi`` process under the same rules: no
other extensions, the guard with the role's tools, and the agent's connectors when the
role's tools reach them.

Connectors: Pi's built-in MCP support (``-e builtin:mcp``, since ``--no-extensions`` turns
it off) and ``pi_mcp.ts``, which registers the agent's servers for the session from the
file named in ``FIRSTLINE_PI_MCP``. Their tools are declared directly (``exposure: direct``);
a tool the agent is not allowed is hidden, and ``--tools`` names the allowed ones
(``mcp__<server>__<tool>``). The servers of the user's own Pi config are excluded.

Pi has no web tools; an agent with ``WebFetch`` / ``WebSearch`` gets ``web_tools.py``
(``mcp__swarm_web__fetch`` / ``__search``) the same way. Search needs a key
(``FIRSTLINE_WEB_SEARCH_KEY``); without one, the run says the agent has no web search.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from firstline.providers import mcp
from firstline.providers.base import AgentRequest, CliProvider, StreamMessage, Usage, try_json
from firstline.providers.limits import shell_rule

PI_MCP_EXTENSION = Path(__file__).with_name("pi_mcp.ts")
PI_GUARD_EXTENSION = Path(__file__).with_name("pi_guard.ts")
PI_SUBAGENT_EXTENSION = Path(__file__).with_name("pi_subagent.ts")
from firstline.providers.limits import WEB_SERVER as WEB  # noqa: E402
from firstline.providers.limits import no_search_notice, web_search_env, web_server, web_wanted  # noqa: E402
from firstline.providers.web_tools import search_configured  # noqa: E402


def wants_web(tools: list[str], permission_mode: str) -> list[str]:
    """The web tools Pi can give this agent (search only when a search key is set)."""
    return [t for t in web_wanted(tools, permission_mode) if t != "search" or search_configured()]

_TOOL_MAP = {"Read": "read", "Write": "write", "Edit": "edit", "MultiEdit": "edit", "NotebookEdit": "edit", "Bash": "bash", "Grep": "grep", "Glob": "find", "LS": "ls"}
_READ_ONLY = ("read", "grep", "find", "ls")


def pi_tool(tool: str) -> str | None:
    """A Claude Code tool name → Pi's (None = Pi has no such tool; web and MCP tools included)."""
    return _TOOL_MAP.get(tool.split("(", 1)[0].strip())


def guard_rules(tools: list[str], permission_mode: str, write_roots: list[str]) -> dict[str, Any]:
    """What ``pi_guard.ts`` enforces for these tools, as the other coding agents would."""
    if permission_mode == "bypass":
        return {"tools": None, "shell": "any", "write_roots": None}
    names = list(dict.fromkeys(x for x in (pi_tool(t) for t in tools) if x))
    if permission_mode == "plan":
        names = [t for t in names if t in _READ_ONLY]
        roots: list[str] = []
    else:
        roots = list(dict.fromkeys(write_roots))
    shell, prefixes = shell_rule(tools, permission_mode) if "bash" in names else ("none", [])
    return {"tools": names, "shell": shell, "prefixes": prefixes, "write_roots": roots}


class PiProvider(CliProvider):
    id = "pi"
    label = "Pi"
    binary_env = "PI_PATH"
    default_binary = "pi"
    prompt_delivery = "file"
    api_key_env = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GOOGLE_API_KEY")
    passthrough_env = ("PI_HOME", "PI_CONFIG_DIR", "PI_CODING_AGENT_DIR")
    suggested_models = ("openai/gpt-6-luna", "openai/gpt-6.1-sol", "anthropic/claude-opus-4-8", "anthropic/claude-sonnet-4-6")

    supports_resume = True  # --session-dir in the run folder + --session-id
    restricts_shell = True  # pi_guard.ts
    supports_mcp = True  # builtin:mcp + pi_mcp.ts
    native_subagents = True  # pi_subagent.ts
    spawn_hint = ("## Your team (each role is a subagent: call the `subagent` tool with `agent` set to the role id and "
                  "`task` set to the brief and what to return; pass `tasks: [...]` to run several at once)")

    def __init__(self) -> None:
        self._text_buffer: list[str] = []
        self._team: list[dict[str, Any]] = []
        self._granted: list[mcp.Grant] = []
        self._web = False
        self._env: dict[str, str] = {}

    @property
    def _mcp_on(self) -> bool:
        return bool(self._granted) or self._web

    # --- before the session --------------------------------------------------------

    def prepare_team(self, workspace: str, team: list[dict[str, Any]]):  # type: ignore[override]
        self._team = list(team)  # written with the session's rules in prepare()
        return lambda: None

    def prepare(self, request: AgentRequest) -> str | None:
        out = Path(request.output_file)
        out.parent.mkdir(parents=True, exist_ok=True)
        roots = [request.working_dir, *request.writable_dirs, str(out.parent)]
        guard = guard_rules(request.allowed_tools, request.permission_mode, roots)
        self._granted = mcp.grants(request.mcp_config, request.allowed_tools, request.disallowed_tools, request.permission_mode)
        self._env = {"FIRSTLINE_PI_GUARD": json.dumps(guard)}
        web = set(wants_web(request.allowed_tools, request.permission_mode))
        for r in self._team:
            web |= set(wants_web(list(r.get("tools") or request.allowed_tools), request.permission_mode))
        self._web = bool(web)
        if self._mcp_on:
            servers: dict[str, Any] = {}
            if self._web:
                servers[WEB] = {**web_server(sorted(web)), "exposure": "direct"}
                self._env.update(web_search_env())
            for g in self._granted:
                exposure: dict[str, str] = {"*": "hidden", **{t: "direct" for t in g.tools}} if g.tools is not None else {}
                exposure.update({t: "hidden" for t in g.denied})
                servers[g.name] = {**g.config, "exposure": "direct", **({"toolExposure": exposure} if exposure else {})}
            mcp_file = out.with_suffix(".mcp.json")
            mcp_file.write_text(json.dumps({"mcpServers": servers}, indent=2), encoding="utf-8")
            self._env["FIRSTLINE_PI_MCP"] = str(mcp_file)
        if self._team and request.options.get("subagents", True) and request.permission_mode != "plan":
            roles = {}
            for r in self._team:
                tools = list(r.get("tools") or request.allowed_tools)
                roles[str(r["id"])] = {
                    "description": r.get("description") or "", "instructions": r.get("instructions") or "",
                    "tools": self._tools_for(tools, request.permission_mode),
                    "guard": guard_rules(tools, request.permission_mode, roots),
                    "mcp": (any(t.startswith("mcp__") for t in tools) and bool(self._granted)) or bool(wants_web(tools, request.permission_mode)),
                }
            team_file = out.with_suffix(".team.json")
            team_file.write_text(json.dumps({"roles": roles, "model": request.model or "",
                                             "extensions": {"guard": str(PI_GUARD_EXTENSION), "mcp": str(PI_MCP_EXTENSION)}}, indent=2), encoding="utf-8")
            self._env["FIRSTLINE_PI_TEAM"] = str(team_file)
        return None

    def session_env(self, request: AgentRequest) -> dict[str, str]:
        return dict(self._env)

    def notices(self, request: AgentRequest) -> list[str]:
        if "search" in web_wanted(request.allowed_tools, request.permission_mode) and not search_configured():
            return [no_search_notice(self.label)]
        return []

    def _tools_for(self, tools: list[str], permission_mode: str) -> list[str]:
        """The `--tools` list: Pi's own tools, and the connectors' (an `mcp__` entry makes it filter those too)."""
        names = list(dict.fromkeys(x for x in (pi_tool(t) for t in tools) if x))
        if permission_mode == "plan":
            names = [t for t in names if t in _READ_ONLY]
        granted = {g.name: g for g in self._granted}
        for t in tools:
            name = t.split("(", 1)[0].strip()
            if not name.startswith("mcp__"):
                continue
            parts = name.split("__", 2)
            if len(parts) < 2 or parts[1] not in granted:
                continue
            server = re.sub(r"[^A-Za-z0-9_]", "_", parts[1])
            tool = parts[2] if len(parts) > 2 and parts[2] not in ("", "*") else "*"
            names.append(f"mcp__{server}__{re.sub(r'[^A-Za-z0-9_*]', '_', tool)}")
        if permission_mode == "bypass":
            names += [f"mcp__{re.sub(r'[^A-Za-z0-9_]', '_', g)}__*" for g in granted]
        names += [f"mcp__{WEB}__{t}" for t in wants_web(tools, permission_mode)]
        return list(dict.fromkeys(names))

    # --- the command ---------------------------------------------------------------

    def argv(self, request: AgentRequest, prompt_arg: str | None) -> list[str]:
        sessions = Path(request.output_file).parent / "pi_sessions"
        cmd = [self.binary(), "-p", "--mode", "json", "--session-dir", str(sessions)]
        if request.resume_session:
            cmd += ["--session-id", request.resume_session]
        if request.model:
            cmd += ["--model", request.model]
        cmd += ["--no-extensions", "-e", str(PI_GUARD_EXTENSION)]  # nothing of the user's own Pi setup
        if "FIRSTLINE_PI_TEAM" in self._env:
            cmd += ["-e", str(PI_SUBAGENT_EXTENSION)]
        for ext in request.options.get("extensions", []):
            cmd += ["-e", ext]
        if self._mcp_on:
            cmd += ["-e", "builtin:mcp", "-e", str(PI_MCP_EXTENSION)]
            home = Path(os.environ.get("PI_CODING_AGENT_DIR") or Path.home() / ".pi" / "agent")
            theirs = sorted(mcp.user_servers(home / "mcp.json") - {g.name for g in self._granted})
            if theirs:  # the user's own Pi servers stay out of the session
                cmd += ["--exclude-tools", ",".join(f"mcp__{re.sub(r'[^A-Za-z0-9_]', '_', n)}__*" for n in theirs)]
        tools = self._tools_for(request.allowed_tools, request.permission_mode)
        if "FIRSTLINE_PI_TEAM" in self._env:
            tools.append("subagent")  # `--tools` filters extension tools too
        cmd += ["--tools", ",".join(tools)] if tools else ["--no-tools"]
        if request.options.get("thinking"):
            cmd += ["--thinking", str(request.options["thinking"])]
        if request.options.get("system_prompt_file"):
            cmd += ["--append-system-prompt", request.options["system_prompt_file"]]
        cmd += request.extra_args
        cmd += [prompt_arg or "", "The attached file is your complete task. Follow it exactly; do not ask for clarification."]
        return cmd

    def file_instruction(self, path: Path) -> str:
        return f"@{path}"  # Pi attaches the file to the message itself

    # --- the stream ----------------------------------------------------------------

    def parse_line(self, line: str) -> list[StreamMessage]:
        data = try_json(line)
        if data is None:
            return [StreamMessage(kind="raw", text=line)]
        t = data.get("type")
        if t == "session":
            return [StreamMessage(kind="system", text="session", session_id=str(data.get("id") or data.get("sessionId") or ""), raw=data)]
        if t == "message_update":
            ev = data.get("assistantMessageEvent") or {}
            if ev.get("type") == "text_delta":
                self._text_buffer.append(str(ev.get("delta", "")))
            return []
        if t == "message_end":
            msg = data.get("message") or {}
            if msg.get("stopReason") == "error":
                # The model call failed (a 400 for an unsupported model, a lapsed sign-in…):
                # that is the session's result, not an empty answer.
                self._text_buffer.clear()
                return [StreamMessage(kind="result", text=str(msg.get("errorMessage") or "Pi: the model call failed"), is_error=True, raw=data)]
            out: list[StreamMessage] = []
            text = "".join(self._text_buffer).strip()
            self._text_buffer.clear()
            if not text:
                text = _text_from(msg)
            if text and msg.get("role", "assistant") == "assistant":
                out.append(StreamMessage(kind="text", text=text, raw=data))
            for block in msg.get("content") or []:
                if isinstance(block, dict) and block.get("type") in ("toolCall", "tool_use", "tool_call"):
                    out.append(StreamMessage(kind="tool_use", tool=str(block.get("name") or "?"), tool_id=block.get("id"), input=block.get("arguments") or block.get("input"), raw=data))
            u = msg.get("usage")
            if isinstance(u, dict):
                out.append(StreamMessage(kind="system", text="usage", usage=Usage(input_tokens=int(u.get("input", u.get("input_tokens", 0)) or 0), output_tokens=int(u.get("output", u.get("output_tokens", 0)) or 0), cost_usd=float((u.get("cost") or {}).get("total", 0) if isinstance(u.get("cost"), dict) else u.get("cost", 0) or 0), turns=1), raw=data))
            return out
        if t == "tool_execution_start":
            return [StreamMessage(kind="tool_use", tool=str(data.get("toolName") or data.get("name") or "tool"), tool_id=data.get("toolCallId") or data.get("id"), input=data.get("args") or data.get("arguments"), raw=data)]
        if t == "tool_execution_end":
            res = data.get("result")
            if isinstance(res, dict):
                res = "\n".join(str(c.get("text", "")) for c in res.get("content", []) if isinstance(c, dict)) or str(res)
            return [StreamMessage(kind="tool_result", tool=data.get("toolName"), tool_id=data.get("toolCallId") or data.get("id"), output=str(res or "")[:4000], is_error=bool(data.get("isError")), raw=data)]
        if t == "agent_end":
            msgs = data.get("messages") or []
            last = next((m for m in reversed(msgs) if isinstance(m, dict) and m.get("role") == "assistant"), None)
            text = _text_from(last) if last else ""
            failed = [m for m in msgs if isinstance(m, dict) and (m.get("isError") or m.get("stopReason") == "error")]
            if failed and isinstance(last, dict) and last.get("stopReason") == "error":
                text = str(last.get("errorMessage") or text or "Pi: the model call failed")
            return [StreamMessage(kind="result", text=text, is_error=bool(failed) and (last is None or last.get("stopReason") == "error"), raw={"type": "agent_end"})]
        return [StreamMessage(kind="raw", text=line, raw=data)]


def _text_from(msg: dict[str, Any] | None) -> str:
    if not msg:
        return ""
    content = msg.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return "\n".join(str(b.get("text", "")) for b in content if isinstance(b, dict) and b.get("type") == "text").strip()
    return ""
