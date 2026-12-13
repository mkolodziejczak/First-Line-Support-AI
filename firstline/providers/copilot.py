"""GitHub Copilot CLI provider — ``copilot -p <prompt> --output-format json --no-ask-user``.

Copilot streams JSONL events (``assistant.message``, ``tool.execution_start`` /
``_complete``, ``subagent.*``, and a closing ``result`` with the session id). The
lead's last message is the session's output; messages from inside a subagent carry
``parentToolCallId`` and are not the lead's answer. A session resumes with
``--resume <session id>``. The prompt goes in a file (``file`` delivery), and the run
folder is added with ``--add-dir`` so the agent may read it and write its notes.

Permissions follow Copilot's own model. ``bypass`` is ``--allow-all`` (tools,
paths and URLs). Otherwise the role's tools are translated to Copilot's kinds
(``Bash(swarm:*)`` → ``shell(swarm:*)``, Write/Edit → ``write``, Read/Glob/Grep →
``read``, WebFetch/WebSearch → ``url``, ``mcp__server__tool`` → ``server(tool)``)
and allowed one by one; paths stay limited to the workspace and the added dirs
(``--disallow-temp-dir``: not the whole system temp folder). A tool outside the list
is refused, since a headless session has no one to ask. Copilot itself lets a few
harmless commands through (``echo``, ``whoami``).

Subagents: each role becomes a custom agent in ``<workspace>/.github/agents/``
for the session, and the owner delegates to it with Copilot's ``task`` tool
(``agent_type`` = the role id), reported here as ``Task`` with ``subagent_type``.

Connectors: the agent's servers go in with ``--additional-mcp-config``, still as ``${VAR}``
references (Copilot fills them in from the session's environment, so no secret is written
to the file). Copilot's built-in servers (``--disable-builtin-mcps``) and the user's own
are kept out. Copilot runs a server's read-only tools without asking, whatever
``--allow-tool`` says, so an agent allowed only some of a server's tools gets the rest
removed with ``--excluded-tools``: the server is asked for its tool list when the session
starts, and a server that cannot be asked refuses the session.

Token usage is not reported (Copilot counts premium requests); cost shows as
unknown. Auth is Copilot's own login, or ``COPILOT_GITHUB_TOKEN`` / ``GH_TOKEN`` /
``GITHUB_TOKEN`` in that order.

Verified against Copilot CLI 1.0.98.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

from firstline.providers import mcp
from firstline.providers.base import AgentRequest, CliProvider, StreamMessage, Usage, try_json
from firstline.providers.limits import WEB_SERVER, has_web, no_search_notice, web_search_env, web_server, web_wanted
from firstline.providers.web_tools import search_configured

# Copilot's own extras that are no agent's tools on the other coding agents.
EXTRA_TOOLS = ("sql", "session_store_sql", "skill", "run_dynamic_workflow", "dynamic_workflows_manage", "fetch_copilot_cli_documentation")

_KIND = {"Write": "write", "Edit": "write", "MultiEdit": "write", "NotebookEdit": "write",
         "Read": "read", "Glob": "read", "Grep": "read", "LS": "read",
         "WebFetch": "url", "WebSearch": "url", "Bash": "shell"}

# Copilot's own tool names → the names the engine reads (board, continuity, the trace).
_SEEN_AS = {"task": "Task", "powershell": "Bash", "bash": "Bash", "shell": "Bash", "view": "Read",
            "edit": "Edit", "create": "Write", "grep": "Grep", "glob": "Glob", "web_fetch": "WebFetch"}


_ALIAS = {"Bash": "execute", "Read": "read", "NotebookRead": "read", "Write": "edit", "Edit": "edit", "MultiEdit": "edit",
          "NotebookEdit": "edit", "Grep": "search", "Glob": "search", "LS": "search", "WebFetch": "web", "WebSearch": "web",
          "TodoWrite": "todo", "Task": "agent", "Agent": "agent"}


def agent_tools(tools: list[str]) -> list[str]:
    """Role tools → the aliases a Copilot custom agent's ``tools:`` list takes."""
    out = []
    for t in tools:
        name = t.split("(", 1)[0].strip()
        if name.startswith("mcp__"):
            parts = name.split("__")
            out.append(f"{parts[1]}/{parts[2]}" if len(parts) > 2 and parts[2] else f"{parts[1]}/*")
        elif name in _ALIAS:
            out.append(_ALIAS[name])
    return out


def copilot_tool(tool: str) -> str | None:
    """A Claude Code tool name → Copilot's permission syntax (None = no equivalent)."""
    m = re.match(r"^(\w+)\((.*)\)$", tool.strip())
    name, arg = (m.group(1), m.group(2)) if m else (tool.strip(), "")
    if name.startswith("mcp__"):
        parts = name.split("__")
        return f"{parts[1]}({parts[2]})" if len(parts) > 2 and parts[2] else parts[1]
    kind = _KIND.get(name)
    if kind is None:
        return None
    if kind == "shell" and arg:
        return f"shell({arg})"
    return kind


class CopilotProvider(CliProvider):
    id = "copilot"
    label = "Copilot CLI"
    binary_env = "COPILOT_PATH"
    default_binary = "copilot"
    prompt_delivery = "file"
    api_key_env = ()  # Copilot is seat-licensed; no per-token key to guard
    passthrough_env = ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "COPILOT_MODEL", "COPILOT_HOME")
    suggested_models = ("auto", "auto:efficiency", "auto:balance", "auto:intelligence")  # auto: Copilot picks from what the seat allows
    # A seat may allow no model by name, only Auto; its routing profile is the tier.
    tiers = {"fast": "auto:efficiency", "strong": "auto:intelligence"}
    restricts_shell = True  # shell(swarm:*)
    supports_resume = True  # --resume <session id>
    supports_mcp = True  # --additional-mcp-config
    native_subagents = True  # .github/agents/<role>.agent.md
    spawn_hint = ("## Your team (each role is a custom agent of this session: delegate to it with your task tool, "
                  "setting agent_type to its id; several can run in parallel)")

    def __init__(self) -> None:
        self._answer = ""  # the lead's last message: the session's output
        self._mcp_args: list[str] = []
        self._search = False

    def session_env(self, request: AgentRequest) -> dict[str, str]:
        return web_search_env() if self._search else {}

    def notices(self, request: AgentRequest) -> list[str]:
        if "search" in web_wanted(request.allowed_tools, request.permission_mode) and not search_configured():
            return [no_search_notice(self.label)]
        return []

    def prepare(self, request: AgentRequest) -> str | None:
        granted = mcp.grants(request.mcp_config, request.allowed_tools, request.disallowed_tools, request.permission_mode)
        args = ["--disable-builtin-mcps"]  # Copilot's own GitHub servers are not the agent's
        home = Path(os.environ.get("COPILOT_HOME") or Path.home() / ".copilot")
        for name in sorted(mcp.user_servers(home / "mcp-config.json") - {g.name for g in granted}):
            args += ["--disable-mcp-server", name]
        excluded: list[str] = list(EXTRA_TOOLS)
        if not has_web(request.allowed_tools, request.permission_mode):
            excluded.append("web_fetch")
        servers = {g.name: g.config for g in granted}
        self._search = "search" in web_wanted(request.allowed_tools, request.permission_mode) and search_configured()
        if self._search:
            servers[WEB_SERVER] = web_server(["search"])
        if servers:
            cfg_file = Path(request.output_file).with_suffix(".mcp.json")
            cfg_file.parent.mkdir(parents=True, exist_ok=True)
            cfg_file.write_text(json.dumps({"mcpServers": servers}, indent=2), encoding="utf-8")
            args += ["--additional-mcp-config", f"@{cfg_file}"]
            env = mcp.env_for(request.mcp_config)
            for g in granted:
                excluded += [f"{g.name}-{t}" for t in g.denied]
                if g.tools is None:
                    continue
                try:
                    offered = mcp.list_tools(g.config, env=env)
                except Exception as exc:  # noqa: BLE001
                    return (f"{self.label} cannot be held to some of {g.name}'s tools without knowing them, and the server "
                            f"could not be asked for its tool list ({exc}).")
                excluded += [f"{g.name}-{t}" for t in offered if t not in g.tools]
        if excluded:
            args.append("--excluded-tools=" + ",".join(dict.fromkeys(excluded)))
        self._mcp_args = args
        return None

    def binary(self) -> str:
        found = super().binary()
        if os.name == "nt" and shutil.which(found) is None and not os.getenv(self.binary_env):
            # The Windows installer puts copilot.exe here and adds it to the user's PATH,
            # which a server started before the install does not see.
            local = Path(os.environ.get("LOCALAPPDATA", "")) / "GitHubCopilotCLI" / "copilot.exe"
            if local.is_file():
                return str(local)
        return found

    def prepare_team(self, workspace: str, team: list[dict[str, Any]]):  # type: ignore[override]
        from firstline.providers.team_files import markdown_agent, write_team

        render = markdown_agent(tools=agent_tools, tools_as_list=True, model_field=False, max_body=30000)
        return write_team(workspace, ".github/agents", team, suffix=".agent.md", render=render)

    def argv(self, request: AgentRequest, prompt_arg: str | None) -> list[str]:
        cmd = [self.binary(), "-p", prompt_arg or "", "--no-ask-user", "--output-format", "json", "--disallow-temp-dir"]
        if request.resume_session:
            cmd += ["--resume", request.resume_session]
        if request.model:
            model, _, tier = request.model.partition(":")  # auto:efficiency → Auto with that routing profile
            cmd += ["--model", model, *(["--auto-tier", tier] if tier else [])]
        if request.permission_mode == "bypass":
            cmd += ["--allow-all"]
        else:
            tools = list(request.allowed_tools)
            if request.permission_mode == "accept_edits":
                tools = [t for t in tools if not t.startswith("Bash")] + ["Write", "Read"]
            allowed = list(dict.fromkeys(x for x in (copilot_tool(t) for t in tools) if x))
            if self._search:
                allowed.append(f"{WEB_SERVER}(search)")
            if request.permission_mode == "plan":
                allowed = [a for a in allowed if a in ("read",)]
            if allowed:
                cmd += ["--allow-tool=" + ", ".join(allowed)]
            denied = list(dict.fromkeys(x for x in (copilot_tool(t) for t in request.disallowed_tools) if x))
            denied += [f"write({Path(d).resolve()})" for d in request.readable_dirs]  # added to read, never to write
            if denied:
                cmd += ["--deny-tool=" + ", ".join(denied)]
        out_dir = str(_parent(request.output_file))
        for d in dict.fromkeys([request.working_dir, *request.writable_dirs, *request.readable_dirs, out_dir]):
            cmd += ["--add-dir", d]
        cmd += self._mcp_args
        cmd += request.extra_args
        return cmd

    def parse_line(self, line: str) -> list[StreamMessage]:
        data = try_json(line)
        if data is None:
            # Not an event: a warning or an error printed on its own line.
            return [StreamMessage(kind="raw", text=line)] if line.strip() else []
        t = str(data.get("type", ""))
        d: dict[str, Any] = data["data"] if isinstance(data.get("data"), dict) else {}
        if data.get("ephemeral") or d.get("parentToolCallId"):
            return []  # streaming deltas, and the inside of a subagent (its result comes back to the lead)
        if t == "assistant.message":
            text = str(d.get("content") or "").strip()
            if not text:
                return []
            self._answer = text
            return [StreamMessage(kind="text", text=text, raw=data)]
        if t == "tool.execution_start":
            name = str(d.get("toolName") or "tool")
            args: dict[str, Any] = d["arguments"] if isinstance(d.get("arguments"), dict) else {}
            if name == "task":
                args = {**args, "subagent_type": args.get("agent_type") or args.get("name") or "subagent"}
            return [StreamMessage(kind="tool_use", tool=_SEEN_AS.get(name, name), tool_id=d.get("toolCallId"), input=args, raw=data)]
        if t == "tool.execution_complete":
            res: dict[str, Any] = d["result"] if isinstance(d.get("result"), dict) else {}
            err: dict[str, Any] = d["error"] if isinstance(d.get("error"), dict) else {}
            out = str(res.get("content") or err.get("message") or "")
            return [StreamMessage(kind="tool_result", tool_id=d.get("toolCallId"), output=out[:4000], is_error=not d.get("success", True), raw=data)]
        if t == "session.error":
            return [StreamMessage(kind="result", text=str(d.get("message") or "Copilot reported an error"), is_error=True, raw=data)]
        if t == "result":
            u = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            usage = Usage(premium_requests=int(u.get("premiumRequests") or 0), duration_ms=int(u.get("sessionDurationMs") or 0), turns=1)
            return [StreamMessage(kind="result", text=self._answer, is_error=data.get("exitCode") not in (0, None),
                                  session_id=data.get("sessionId"), usage=usage, raw=data)]
        return []


def _parent(path: str) -> Path:
    return Path(path).resolve().parent
