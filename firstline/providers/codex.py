"""OpenAI Codex CLI provider — ``codex exec --json``.

Codex streams JSONL *items*: ``thread.started``, ``turn.started``,
``item.started`` / ``item.updated`` / ``item.completed`` carrying an ``item`` of
type ``agent_message``, ``reasoning``, ``command_execution``, ``file_change``,
``mcp_tool_call``, ``web_search``, ``todo_list``…, then ``turn.completed`` with
``usage``. The prompt is read from stdin when the positional argument is ``-``.

Billing: an ``OPENAI_API_KEY`` in the environment bills per token; without it
the CLI uses the ChatGPT sign-in. Same shape as Claude's rule, different name.

Permissions map to Codex's sandbox: ``bypass`` → no sandbox; ``accept_edits`` and
``default`` → ``workspace-write`` with the run folder (and a standing agent's
home) as extra writable roots, so notes and memory can be written while the rest
of the disk and the network stay out of reach; ``plan`` → ``read-only``. Codex
cannot hold the shell to particular commands, so a read-only agent's
``Bash(swarm:*)`` becomes "any command, inside the sandbox". On Windows the
sandbox needs a mode: with none configured, ``workspace-write`` blocks every
command, so the session gets ``windows.sandbox="unelevated"`` unless the user's
Codex config names one.

Subagents: each role becomes a custom agent in ``<workspace>/.codex/agents/``
(one TOML file each) for the session; the owner spawns it with ``spawn_agent``
and ``agent_type`` set to the role id. Subagents inherit the session's sandbox.
``codex exec --json`` does not report the spawn itself, so these subagents get no
board cards of their own.

Resuming is ``codex exec [options] resume <thread id> -``: the subcommand takes
none of the sandbox options, so they all go before it.

Connectors: the agent's servers go in as ``-c mcp_servers.<name>…`` overrides, held to its
tools with ``enabled_tools`` and approved for a headless run with
``default_tools_approval_mode``. Values never go on the command line: they travel in the
session's environment and are named with ``env_vars`` / ``env_http_headers``. The servers
of the user's own Codex config are switched off for the session, and so are Codex *apps*
(ChatGPT-connected accounts), which no other coding agent has.

Board cards for subagents: ``codex exec --json`` does not report spawns, but every spawned
thread is written to ``$CODEX_HOME/sessions`` with its parent's thread id and its role.
The provider follows those files while the session runs (``side_messages``).

Verified against Codex CLI 0.163.0.
"""

from __future__ import annotations

import json
import os
import re
import time
import tomllib
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import sys

from firstline.providers import mcp
from firstline.providers.base import AgentRequest, CliProvider, StreamMessage, Usage, try_json
from firstline.providers.limits import denied_commands, has_web, shell_rule

RESTRICTED_SHELL = Path(__file__).with_name("restricted_shell.py")
FILE_TOOLS = Path(__file__).with_name("file_tools.py")
_COORDINATES = ("FIRSTLINE_RUN_ID", "FIRSTLINE_RUNS", "FIRSTLINE_LIBRARY", "FIRSTLINE_AGENTS", "FIRSTLINE_SERVER_URL",
                "FIRSTLINE_DEFAULT_PROVIDER", "FIRSTLINE_DEFAULT_MODEL")


class CodexProvider(CliProvider):
    id = "codex"
    label = "Codex CLI"
    binary_env = "CODEX_PATH"
    default_binary = "codex"
    prompt_delivery = "stdin"
    api_key_env = ("OPENAI_API_KEY",)
    passthrough_env = ("CODEX_HOME",)
    suggested_models = ("gpt-6.1-sol", "gpt-6-luna", "gpt-6-astra", "gpt-6.1-terra")
    tiers = {"fast": "gpt-6-luna", "strong": "gpt-6.1-sol"}

    supports_resume = True
    restricts_shell = True  # not by command, but the sandbox keeps writes and network in check

    native_subagents = True  # .codex/agents/<role>.toml
    supports_mcp = True  # -c mcp_servers.<name>…
    spawn_hint = ("## Your team (each role is a custom agent of this session: spawn it with spawn_agent, setting agent_type "
                  "to its id, with the brief and what to return; several can run in parallel)")

    def __init__(self) -> None:
        self._mcp_args: list[str] = []
        self._mcp_env: dict[str, str] = {}
        self._thread: str | None = None
        self._started = time.time()
        self._known: set[str] = set()  # our thread and the threads spawned from it
        self._children: dict[str, dict[str, Any]] = {}  # child thread id → {path, offset, settled, done}
        self._seen_files: set[str] = set()
        self._rules: Path | None = None  # the session's command rules, removed when it ends

    def refuse(self, request: AgentRequest) -> str | None:
        return None  # the sandbox holds a read-only agent; connectors are supported

    def prepare(self, request: AgentRequest) -> str | None:
        self._started = time.time()
        self._mcp_args, self._mcp_env = codex_mcp(request)
        self._mcp_args += codex_shell(request) + codex_extras(request) + self._command_rules(request)
        return None

    def _command_rules(self, request: AgentRequest) -> list[str]:
        """Commands the agent must never run (``Bash(git push:*)`` in its disallowed tools), as Codex
        rules: a ``.rules`` file in the project's ``.codex/rules`` and the project trusted for the
        session, which is what makes Codex load it. Removed again when the session ends."""
        denied = denied_commands(request.disallowed_tools)
        if not denied or shell_rule(request.allowed_tools, request.permission_mode)[0] != "any":
            return []  # no shell, or only the commands restricted_shell.py lets through
        rules = Path(request.working_dir) / ".codex" / "rules" / "firstline.rules"
        rules.parent.mkdir(parents=True, exist_ok=True)
        rules.write_text("".join(
            f"prefix_rule(pattern = {json.dumps(words)}, decision = \"forbidden\", "
            f"justification = \"Not allowed in this session: the system commits, pushes and opens the PR.\")\n"
            for words in denied), encoding="utf-8")
        self._rules = rules
        return ["-c", f"projects.{_toml_key(str(Path(request.working_dir)))}.trust_level=\"trusted\""]

    def cleanup(self, request: AgentRequest) -> None:
        if self._rules is None:
            return
        self._rules.unlink(missing_ok=True)
        for d in (self._rules.parent, self._rules.parent.parent):  # .codex/rules, .codex: only if we made them empty
            try:
                d.rmdir()
            except OSError:
                break
        self._rules = None

    def session_env(self, request: AgentRequest) -> dict[str, str]:
        return dict(self._mcp_env)

    def prepare_team(self, workspace: str, team: list[dict[str, Any]]):  # type: ignore[override]
        from firstline.providers.team_files import codex_agent, write_team

        return write_team(workspace, ".codex/agents", team, suffix=".toml", render=codex_agent)

    def argv(self, request: AgentRequest, prompt_arg: str | None) -> list[str]:
        cmd = [self.binary(), "exec", "--json", "--skip-git-repo-check", "-c", "agents.enabled=true"]
        if request.model:
            cmd += ["--model", request.model]
        if request.permission_mode == "bypass":
            cmd += ["--dangerously-bypass-approvals-and-sandbox"]
        elif request.permission_mode == "plan":
            cmd += ["--sandbox", "read-only"]
        else:
            cmd += ["--sandbox", "workspace-write", "-c", 'approval_policy="never"']
            # Not the whole system temp folder: a session there could write anything under it (a
            # repo it must only read, say). Folders it may write stay in writable_roots.
            cmd += ["-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true", "-c", "sandbox_workspace_write.exclude_slash_tmp=true"]
            # A shell like the other coding agents' shells: it reaches the network (installing a
            # dependency, a test hitting a local server).
            if shell_rule(request.allowed_tools, request.permission_mode)[0] == "any":
                cmd += ["-c", "sandbox_workspace_write.network_access=true"]
            roots = [d for d in request.writable_dirs if d != request.working_dir]
            if roots:
                # TOML literal strings: Windows backslashes stay as they are.
                cmd += ["-c", "sandbox_workspace_write.writable_roots=[" + ", ".join(f"'{d}'" for d in roots) + "]"]
        if request.permission_mode != "bypass" and os.name == "nt" and not _windows_sandbox_configured():
            cmd += ["-c", 'windows.sandbox="unelevated"']
        cmd += ["--disable", "apps"]  # ChatGPT-connected accounts: not part of any agent's tools
        cmd += self._mcp_args
        cmd += ["-C", request.working_dir]
        for k, v in request.options.get("config", {}).items():
            cmd += ["-c", f"{k}={v}"]
        cmd += request.extra_args
        if request.resume_session:
            # `codex exec [options] resume <thread id> -`: the options must come first.
            cmd += ["resume", request.resume_session]
        cmd.append("-")  # prompt from stdin
        return cmd

    def parse_line(self, line: str) -> list[StreamMessage]:
        data = try_json(line)
        if data is None:
            return [StreamMessage(kind="raw", text=line)]
        t = data.get("type", "")
        if t == "thread.started":
            self._thread = data.get("thread_id")
            if self._thread:
                self._known.add(self._thread)
            return [StreamMessage(kind="system", text="thread started", session_id=data.get("thread_id"), raw=data)]
        if t == "turn.completed":
            u = data.get("usage") or {}
            usage = Usage(
                input_tokens=int(u.get("input_tokens", 0) or 0),
                output_tokens=int(u.get("output_tokens", 0) or 0),
                cache_read_tokens=int(u.get("cached_input_tokens", 0) or 0),
                turns=1,
            )
            return [StreamMessage(kind="result", text="", usage=usage, raw=data)]
        if t == "turn.failed" or t == "error":
            msg = (data.get("error") or {}).get("message") if isinstance(data.get("error"), dict) else data.get("message") or data.get("error")
            return [StreamMessage(kind="result", text=str(msg or "turn failed"), is_error=True, raw=data)]
        if t in ("item.started", "item.completed", "item.updated"):
            return _item(t, data.get("item") or {}, data)
        return [StreamMessage(kind="raw", text=line, raw=data)]


    # --- subagent threads → board cards -------------------------------------------

    def side_messages(self) -> list[StreamMessage]:
        if not self._thread:
            return []
        out: list[StreamMessage] = []
        for f in _recent_rollouts(self._started):
            key = str(f)
            if key in self._seen_files:
                continue
            first = _first_line(f)
            if first is None:
                continue  # still being written
            self._seen_files.add(key)
            meta = first.get("payload") or {}
            source = meta.get("source")
            spawn = ((source.get("subagent") or {}).get("thread_spawn") or {}) if isinstance(source, dict) else {}
            if not spawn or spawn.get("parent_thread_id") not in self._known:
                continue
            child = str(meta.get("id") or "")
            if not child or child in self._children:
                continue
            self._known.add(child)
            self._children[child] = {"path": f, "offset": 0, "settled": False, "done": False}
            role = str(spawn.get("agent_role") or meta.get("agent_role") or "subagent")
            task = str(spawn.get("agent_path") or "").rsplit("/", 1)[-1].replace("_", " ").strip()
            out.append(StreamMessage(kind="tool_use", tool="Task", tool_id=f"codex:{child}",
                                     input={"subagent_type": role, "description": task or role}, raw={"codex_thread": child}))
        for child, st in self._children.items():
            if st["done"]:
                continue
            for line in _read_new(st):
                p = (try_json(line) or {}).get("payload") or {}
                kind = p.get("type")
                if kind == "thread_settings_applied" and p.get("thread_id") == child:
                    st["settled"] = True  # what follows is the child's own turn, not its parent's copied history
                elif st["settled"] and kind in ("task_complete", "turn_aborted", "error"):
                    st["done"] = True
                    text = str(p.get("last_agent_message") or p.get("message") or p.get("reason") or kind)
                    out.append(StreamMessage(kind="tool_result", tool_id=f"codex:{child}", output=text[:4000],
                                             is_error=kind != "task_complete", raw={"codex_thread": child}))
                    break
        return out


def codex_extras(request: AgentRequest) -> list[str]:
    """Codex's own extras that are no agent's tools on the other coding agents: image generation,
    goals, a sleep tool, a browser, and the web unless the agent has WebSearch/WebFetch."""
    args = ["--disable", "image_generation", "--disable", "goals", "--disable", "sleep_tool", "--disable", "browser_use"]
    if not has_web(request.allowed_tools, request.permission_mode):
        args += ["-c", 'web_search="disabled"']
    return args


def codex_shell(request: AgentRequest) -> list[str]:
    """Codex holds where a command writes (its sandbox), not which command runs. An agent with no
    shell gets Codex's shell turned off; one held to some commands gets ``restricted_shell.py``
    in its place, which runs only those."""
    shell, prefixes = shell_rule(request.allowed_tools, request.permission_mode)
    if shell == "any":
        return []
    # Code mode runs scripts that call the session's tools: off with the shell. (Not
    # code_mode_host: with it off, Codex fails closed and the session has no tools at all.)
    args = ["--disable", "shell_tool", "--disable", "unified_exec", "--disable", "code_mode"]
    if shell == "prefixes":
        names = sorted({*(k for k in request.env if k.startswith("FIRSTLINE_")), *_COORDINATES, "PATH", "PATHEXT", "SYSTEMROOT", "PYTHONIOENCODING"})
        key = "mcp_servers.shell"
        args += ["-c", f"{key}.command={_toml(sys.executable)}", "-c", f"{key}.args={_toml([str(RESTRICTED_SHELL), *prefixes])}",
                 "-c", f"{key}.env_vars={_toml(names)}", "-c", f'{key}.default_tools_approval_mode="approve"']
    # Codex reads files through its shell: without it, the agent's Read/Glob/Grep come from file_tools.py.
    names_ = {t.split("(", 1)[0].strip() for t in request.allowed_tools}
    reads = [t for t, tool in (("read", "Read"), ("glob", "Glob"), ("grep", "Grep")) if tool in names_ or request.permission_mode == "plan"]
    if reads:
        key = "mcp_servers.files"
        args += ["-c", f"{key}.command={_toml(sys.executable)}", "-c", f"{key}.args={_toml([str(FILE_TOOLS), *reads])}",
                 "-c", f"{key}.cwd={_toml(str(request.working_dir))}", "-c", f'{key}.env_vars={_toml(["PATH", "SYSTEMROOT", "PYTHONIOENCODING", "USERPROFILE", "HOME"])}',
                 "-c", f'{key}.default_tools_approval_mode="approve"']
    return args


def codex_mcp(request: AgentRequest) -> tuple[list[str], dict[str, str]]:
    """The agent's servers as ``-c`` overrides, plus the variables they read from the session."""
    granted = mcp.grants(request.mcp_config, request.allowed_tools, request.disallowed_tools, request.permission_mode)
    args: list[str] = []
    env: dict[str, str] = {}
    for g in granted:
        key = f"mcp_servers.{_toml_key(g.name)}"
        cfg = g.config
        if mcp.is_http(cfg):
            args += ["-c", f"{key}.url={_toml(mcp.expand(str(cfg['url'])))}"]
            headers: dict[str, str] = {}
            for i, (h, v) in enumerate((cfg.get("headers") or {}).items()):
                var = f"FIRSTLINE_MCP_{_env_safe(g.name)}_H{i}"
                env[var] = mcp.expand(str(v))
                headers[str(h)] = var
            if headers:
                args += ["-c", f"{key}.env_http_headers={_toml(headers)}"]
        else:
            args += ["-c", f"{key}.command={_toml(str(cfg['command']))}", "-c", f"{key}.args={_toml([str(a) for a in cfg.get('args') or []])}"]
            if cfg.get("cwd"):
                args += ["-c", f"{key}.cwd={_toml(str(cfg['cwd']))}"]
            names = []
            for k, v in (cfg.get("env") or {}).items():
                env[str(k)] = mcp.expand(str(v))
                names.append(str(k))
            if names:
                args += ["-c", f"{key}.env_vars={_toml(names)}"]
        if g.tools is not None:
            args += ["-c", f"{key}.enabled_tools={_toml(g.tools)}"]
        if g.denied:
            args += ["-c", f"{key}.disabled_tools={_toml(g.denied)}"]
        # Headless: nobody can approve a call, and the tools are already the agent's allowed ones.
        args += ["-c", f'{key}.default_tools_approval_mode="approve"']
    ours = {g.name for g in granted}
    for name in sorted(_user_servers() - ours):
        args += ["-c", f"mcp_servers.{_toml_key(name)}.enabled=false"]  # the user's own servers stay out
    return args, env


def _user_servers() -> set[str]:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        cfg = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return set()
    servers = cfg.get("mcp_servers") or {}
    return {str(k) for k in servers} if isinstance(servers, dict) else set()


_BARE = re.compile(r"^[A-Za-z0-9_-]+$")


def _toml_key(k: str) -> str:
    return k if _BARE.match(k) else json.dumps(k)


def _toml(v: Any) -> str:
    """A TOML value; strings literal ('…') where they can be, so Windows paths stay as they are."""
    if isinstance(v, str):
        return f"'{v}'" if "'" not in v and "\n" not in v else json.dumps(v)
    if isinstance(v, list):
        return "[" + ", ".join(_toml(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{" + ", ".join(f"{_toml_key(str(k))} = {_toml(x)}" for k, x in v.items()) + "}"
    return json.dumps(v)


def _env_safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "_", name).upper()


def _sessions_root() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"


def _recent_rollouts(since: float) -> list[Path]:
    """Session files written since the run started (their folders are named by local date)."""
    root = _sessions_root()
    start = datetime.fromtimestamp(since)
    days = {(start + timedelta(days=d)).strftime("%Y/%m/%d") for d in (-1, 0)} | {datetime.now().strftime("%Y/%m/%d")}
    out = []
    for day in sorted(days):
        d = root / day
        if not d.is_dir():
            continue
        for f in d.glob("rollout-*.jsonl"):
            try:
                if f.stat().st_mtime >= since - 5:
                    out.append(f)
            except OSError:
                continue
    return out


def _first_line(f: Path) -> dict[str, Any] | None:
    try:
        with open(f, encoding="utf-8", errors="replace") as fh:
            line = fh.readline()
    except OSError:
        return None
    return try_json(line.strip()) if line.endswith("\n") else None


def _read_new(st: dict[str, Any]) -> list[str]:
    """Whole lines appended to a child's file since the last look."""
    try:
        with open(st["path"], "rb") as fh:
            fh.seek(st["offset"])
            chunk = fh.read()
    except OSError:
        return []
    end = chunk.rfind(b"\n")
    if end < 0:
        return []
    st["offset"] += end + 1
    return chunk[: end + 1].decode("utf-8", errors="replace").splitlines()


def _windows_sandbox_configured() -> bool:
    """Has the user picked a Windows sandbox mode in their own Codex config?"""
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        cfg = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return False
    return bool((cfg.get("windows") or {}).get("sandbox"))


def _item(event: str, item: dict[str, Any], raw: dict[str, Any]) -> list[StreamMessage]:
    it = item.get("type", "")
    iid = item.get("id")
    if it == "agent_message":
        if event != "item.completed":
            return []
        return [StreamMessage(kind="text", text=str(item.get("text", "")), raw=raw)]
    if it == "reasoning":
        if event != "item.completed":
            return []
        return [StreamMessage(kind="thinking", text=str(item.get("text", "")), raw=raw)]
    if it == "command_execution":
        if event == "item.started":
            return [StreamMessage(kind="tool_use", tool="Bash", tool_id=iid, input={"command": item.get("command")}, raw=raw)]
        if event == "item.completed":
            out = str(item.get("aggregated_output", "") or "")
            code = item.get("exit_code")
            return [StreamMessage(kind="tool_result", tool="Bash", tool_id=iid, output=out, is_error=code not in (0, None), raw=raw)]
        return []
    if it == "file_change":
        if event == "item.completed":
            changes = item.get("changes") or []
            paths = [c.get("path") for c in changes if isinstance(c, dict)]
            return [
                StreamMessage(kind="tool_use", tool="Edit", tool_id=iid, input={"file_path": ", ".join(str(p) for p in paths)}, raw=raw),
                StreamMessage(kind="tool_result", tool="Edit", tool_id=iid, output=f"{len(paths)} file(s) changed", raw=raw),
            ]
        return []
    if it == "mcp_tool_call":
        name = f"{item.get('server', 'mcp')}.{item.get('tool', '?')}"
        if event == "item.started":
            return [StreamMessage(kind="tool_use", tool=name, tool_id=iid, input=item.get("arguments"), raw=raw)]
        if event == "item.completed":
            return [StreamMessage(kind="tool_result", tool=name, tool_id=iid, output=str(item.get("result", ""))[:4000], is_error=item.get("status") == "failed", raw=raw)]
        return []
    if it == "web_search":
        if event == "item.started":
            return [StreamMessage(kind="tool_use", tool="WebSearch", tool_id=iid, input={"query": item.get("query")}, raw=raw)]
        return []
    if it == "todo_list":
        # Codex's own plan — surfaced as a board update by the runner.
        items = item.get("items") or []
        return [StreamMessage(kind="system", text="todo_list", input={"todos": items}, raw=raw)]
    return []
