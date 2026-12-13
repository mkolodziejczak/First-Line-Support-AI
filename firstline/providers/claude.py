"""Claude Code provider — ``claude -p --output-format stream-json --verbose``.

Ported from Builder-Harness's ``claude_cli.py`` with the two load-bearing spawn
details intact (prompt over stdin; whitelisted environment — see ``base.py``).
Normalises Claude's stream: ``assistant`` messages carry text and ``tool_use``
blocks, ``user`` messages carry ``tool_result`` blocks, and the terminal
``result`` carries usage, cost and ``is_error``.
"""

from __future__ import annotations

from typing import Any

from firstline.providers.base import (
    AgentRequest,
    AgentResponse,
    CliProvider,
    RetryCode,
    SpawnResult,
    StreamMessage,
    Usage,
    truncate,
    try_json,
)


def _usage_of(result: dict[str, Any]) -> Usage:
    u = result.get("usage") or {}
    return Usage(
        input_tokens=int(u.get("input_tokens", 0) or 0),
        output_tokens=int(u.get("output_tokens", 0) or 0),
        cache_read_tokens=int(u.get("cache_read_input_tokens", 0) or 0),
        cache_creation_tokens=int(u.get("cache_creation_input_tokens", 0) or 0),
        cost_usd=float(result.get("total_cost_usd", 0.0) or 0.0),
        turns=int(result.get("num_turns", 0) or 0),
        duration_ms=int(result.get("duration_ms", 0) or 0),
    )


_WRITE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")


def _rule_path(path: str) -> str:
    """An absolute directory as a Claude permission-rule path: ``//`` + POSIX path.

    Windows drives are written the way Claude Code matches them — ``C:\\x`` becomes
    ``//c/x`` (``//C:/x`` silently matches nothing).
    """
    from pathlib import Path

    p = Path(path).resolve().as_posix()
    if len(p) > 1 and p[1] == ":":
        p = "/" + p[0].lower() + p[2:]
    return "/" + p


def _confine_writes(tools: list[str], dirs: list[str]) -> list[str]:
    """Bare file-writing tools become rules scoped to the working dir and ``dirs``.

    A bare ``Write`` allows writing anywhere; a read-only agent may only write its
    own home (the working dir) and what the run needs from it (handoff notes).
    Explicit rules such as ``Edit(docs/**)`` are kept as given.
    """
    if not any(t in _WRITE_TOOLS for t in tools):
        return tools
    out = [t for t in tools if t not in _WRITE_TOOLS]
    out.append("Edit(./**)")
    out += [f"Edit({_rule_path(d)}/**)" for d in dirs]
    return out


def parse_claude_line(line: str) -> list[StreamMessage]:
    data = try_json(line)
    if data is None:
        return [StreamMessage(kind="raw", text=line)]
    t = data.get("type")
    sid = data.get("session_id")
    if t == "system":
        return [StreamMessage(kind="system", text=str(data.get("subtype", "system")), session_id=sid, raw=data)]
    if t == "assistant":
        out: list[StreamMessage] = []
        content = (data.get("message") or {}).get("content") or []
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                bt = block.get("type")
                if bt == "text" and block.get("text", "").strip():
                    out.append(StreamMessage(kind="text", text=block["text"], session_id=sid, raw=data))
                elif bt == "thinking" and block.get("thinking"):
                    out.append(StreamMessage(kind="thinking", text=str(block["thinking"]), session_id=sid, raw=data))
                elif bt == "tool_use":
                    out.append(StreamMessage(kind="tool_use", tool=str(block.get("name", "?")), tool_id=block.get("id"), input=block.get("input", {}), session_id=sid, raw=data))
        return out
    if t == "user":
        out = []
        content = (data.get("message") or {}).get("content") or []
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    c = block.get("content")
                    if isinstance(c, list):
                        c = "\n".join(x.get("text", "") for x in c if isinstance(x, dict))
                    out.append(StreamMessage(kind="tool_result", tool_id=block.get("tool_use_id"), output=str(c or ""), is_error=bool(block.get("is_error")), session_id=sid, raw=data))
        return out
    if t == "result":
        is_err = bool(data.get("is_error")) or data.get("subtype") == "error_during_execution"
        text = str(data.get("result") or ("" if not is_err else data.get("subtype", "error")))
        return [StreamMessage(kind="result", text=text, is_error=is_err, usage=_usage_of(data), session_id=sid, raw=data)]
    return [StreamMessage(kind="raw", text=line, raw=data)]


class ClaudeProvider(CliProvider):
    id = "claude"
    label = "Claude Code"
    binary_env = "CLAUDE_CODE_PATH"
    default_binary = "claude"
    prompt_delivery = "stdin"
    api_key_env = ("ANTHROPIC_API_KEY",)
    # The agent's connector variables are forwarded by the base class (those its mcp.json references).
    passthrough_env = ("CLAUDE_CODE_PATH", "CLAUDE_CONFIG_DIR", "CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR")
    supports_mcp = True  # --mcp-config
    suggested_models = ("opus", "sonnet", "haiku", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5")
    tiers = {"fast": "haiku", "strong": "sonnet"}

    supports_resume = True
    native_subagents = True  # .claude/agents/<role>.md, spawned with the Task tool
    restricts_shell = True  # Bash(swarm:*)

    def argv(self, request: AgentRequest, prompt_arg: str | None) -> list[str]:
        cmd = [self.binary(), "-p", *(["--model", request.model] if request.model else []), "--output-format", "stream-json", "--verbose"]
        if request.resume_session:
            cmd += ["--resume", request.resume_session]
        if request.permission_mode == "bypass":
            cmd.append("--dangerously-skip-permissions")
        elif request.permission_mode == "default":
            # Say it explicitly: with no flag a headless session inherits the CLI's own
            # default (`auto` in recent versions), which approves tools outside the
            # allowlist — a read-only agent would run any shell command.
            cmd += ["--permission-mode", "default"]
        elif request.permission_mode == "accept_edits":
            cmd += ["--permission-mode", "acceptEdits"]
        elif request.permission_mode == "plan":
            cmd += ["--permission-mode", "plan"]
        allowed = list(request.allowed_tools)
        if request.permission_mode == "default":
            allowed = _confine_writes(allowed, request.writable_dirs)
            for d in request.writable_dirs:
                cmd += ["--add-dir", d]
        # Readable only: added for access, while the write rules above never reach them.
        for d in request.readable_dirs:
            cmd += ["--add-dir", d]
        if allowed:
            cmd += ["--allowedTools", ",".join(allowed)]
        if request.disallowed_tools:
            cmd += ["--disallowedTools", ",".join(request.disallowed_tools)]
        if request.mcp_config:
            cmd += ["--mcp-config", request.mcp_config]
        # Only the agent's own servers: never the MCP servers of the user's Claude Code setup.
        cmd.append("--strict-mcp-config")
        if request.settings:
            cmd += ["--settings", request.settings]
        if request.options.get("max_turns"):
            cmd += ["--max-turns", str(request.options["max_turns"])]
        cmd += request.extra_args
        return cmd

    def session_env(self, request: AgentRequest) -> dict[str, str]:
        # The connectors of the user's claude.ai account (Gmail, Drive…) are not the agent's either.
        return {"ENABLE_CLAUDEAI_MCP_SERVERS": "false"}

    def parse_line(self, line: str) -> list[StreamMessage]:
        return parse_claude_line(line)

    def prepare_team(self, workspace: str, team: list[dict[str, Any]]):  # type: ignore[override]
        from firstline.providers.team_files import write_team

        return write_team(workspace, ".claude/agents", team)

    def finalize(self, request: AgentRequest, messages: list[StreamMessage], spawn: SpawnResult) -> AgentResponse:
        resp = super().finalize(request, messages, spawn)
        # Claude's `error_during_execution` subtype is retryable transport-ish noise.
        result = next((m for m in reversed(messages) if m.kind == "result"), None)
        if result is not None and result.raw.get("subtype") == "error_during_execution" and not resp.success:
            resp.retry_code = RetryCode.ERROR_DURING_EXECUTION
            resp.output = truncate("Error during execution: agent errored and returned no result")
        return resp
