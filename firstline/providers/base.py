"""The provider contract — what makes the engine agent-agnostic.

A *provider* is one coding-agent CLI: Claude Code, Codex CLI, Copilot CLI, Pi.
Each knows how to build its own argv, how to deliver a prompt (stdin, a flag, or
a file the prompt tells it to read), and how to read its own streaming output.
Everything above this layer — the runner, the board, the monitor — sees only
``StreamMessage`` and ``AgentResponse``, which are the same for every CLI.

Adding a CLI is: subclass ``CliProvider``, implement ``argv`` and ``parse_line``,
register. Or, for a CLI whose shape fits one of the built-in parsers, declare a
``custom`` provider in YAML with no Python at all (see ``custom.py``).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Final, Literal

from firstline.providers import procs

# ---------------------------------------------------------------------------
# Normalised types
# ---------------------------------------------------------------------------


class RetryCode(str, Enum):
    CLI_ERROR = "cli_error"  # non-zero exit
    TIMEOUT_ERROR = "timeout_error"
    EXECUTION_ERROR = "execution_error"  # exception around the spawn itself
    ERROR_DURING_EXECUTION = "error_during_execution"  # agent errored, no result
    RATE_LIMIT = "rate_limit"  # a WAIT, never a failure
    CANCELLED = "cancelled"
    NONE = "none"


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    cost_usd: float = 0.0
    turns: int = 0
    duration_ms: int = 0
    # Copilot CLI counts premium requests instead of tokens and dollars.
    premium_requests: int = 0

    def add(self, other: Usage) -> None:
        self.premium_requests += other.premium_requests
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_read_tokens += other.cache_read_tokens
        self.cache_creation_tokens += other.cache_creation_tokens
        self.cost_usd += other.cost_usd
        self.turns += other.turns
        self.duration_ms += other.duration_ms


@dataclass
class AgentRequest:
    """One invocation, provider-neutral. Providers ignore what they cannot map."""

    prompt: str
    model: str
    working_dir: str
    output_file: str  # raw transcript, one provider line per line
    timeout_s: int = 3600
    allowed_tools: list[str] = field(default_factory=list)
    disallowed_tools: list[str] = field(default_factory=list)
    permission_mode: str = "bypass"  # bypass | accept_edits | plan | default
    mcp_config: str | None = None
    settings: str | None = None
    extra_args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    # Provider-specific knobs from the spec (`agent.provider_options`).
    options: dict[str, Any] = field(default_factory=dict)
    # Continue an earlier session of this provider (its own session/thread id)
    # instead of starting a new one. Providers without `supports_resume` ignore it.
    resume_session: str | None = None
    # Directories besides `working_dir` the session must be able to write (the run
    # dir for handoff notes, a standing agent's home). Under `default` permissions
    # file writes are confined to these and the working dir.
    writable_dirs: list[str] = field(default_factory=list)
    # Directories the session may read but never write (a repo the chat agent answers about).
    readable_dirs: list[str] = field(default_factory=list)


MessageKind = Literal["text", "thinking", "tool_use", "tool_result", "result", "system", "raw"]


@dataclass
class StreamMessage:
    """One normalised event from an agent's output stream."""

    kind: MessageKind
    text: str = ""
    tool: str | None = None
    tool_id: str | None = None
    input: Any = None
    output: str = ""
    is_error: bool = False
    usage: Usage | None = None
    session_id: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class AgentResponse:
    output: str
    success: bool
    session_id: str | None = None
    retry_code: RetryCode = RetryCode.NONE
    usage: Usage = field(default_factory=Usage)
    stderr: str = ""
    exit_code: int | None = None
    duration_s: float = 0.0


MessageCallback = Callable[[StreamMessage], None]


# ---------------------------------------------------------------------------
# Environment whitelist — shared by every CLI provider
# ---------------------------------------------------------------------------

_PASSTHROUGH_ENV: Final[tuple[str, ...]] = (
    "HOME", "USER", "PATH", "SHELL", "TERM", "LANG", "LC_ALL", "PYTHONPATH",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME",
    # Node/Bun-based CLIs will not start on Windows without these.
    "SYSTEMROOT", "SystemRoot", "SystemDrive", "windir", "COMSPEC", "PATHEXT",
    "USERPROFILE", "USERNAME", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA",
    "PROGRAMDATA", "ProgramFiles", "ProgramFiles(x86)", "TEMP", "TMP",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
    # Proxies.
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
)


# Values no session may see whatever variable carries them (the GitHub token the system pushes
# with: an agent holding it could push or merge by itself). Registered by the server at start.
_WITHHELD: set[str] = set()


def withhold(*values: str) -> None:
    _WITHHELD.update(v for v in values if v)


# Model tiers: firstline's agents ask for "fast" (triage) or "strong" (judging duplicates), and
# each CLI names its own models for them. Claude's short names are read as tiers on the others.
TIER_OF: Final[dict[str, str]] = {"haiku": "fast", "sonnet": "strong", "opus": "strong"}


def safe_env(passthrough: tuple[str, ...] = (), extra: dict[str, str] | None = None) -> dict[str, str]:
    """A whitelisted environment — never raw ``os.environ``.

    Credentials the swarm has no use for are simply not forwarded. A provider
    that needs its own auth variables (``GH_TOKEN`` for Copilot, say) names them
    in ``passthrough``; nothing else leaks into the child.
    """
    names = (*_PASSTHROUGH_ENV, *passthrough)
    env: dict[str, str | None] = {n: os.getenv(n) for n in names}
    # The engine's own coordinates, so a `swarm ask` run from inside an agent
    # session can find the library, nest under the caller and report upstream.
    for n in ("FIRSTLINE_RUN_ID", "FIRSTLINE_RUNS", "FIRSTLINE_LIBRARY", "FIRSTLINE_AGENTS", "FIRSTLINE_SERVER_URL", "FIRSTLINE_DEFAULT_PROVIDER", "FIRSTLINE_DEFAULT_MODEL"):
        if os.getenv(n):
            env[n] = os.getenv(n)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PWD"] = os.getcwd()
    if extra:
        env.update(extra)
    return {k: v for k, v in env.items() if v is not None and v not in _WITHHELD}


# ---------------------------------------------------------------------------
# The generic spawn
# ---------------------------------------------------------------------------

PromptDelivery = Literal["stdin", "arg", "file"]


@dataclass
class SpawnResult:
    exit_code: int | None
    stderr: str
    timed_out: bool
    cancelled: bool
    duration_s: float
    lines: int


class CliProvider:
    """Base class: a CLI that streams lines. Subclasses fill in the shape.

    ``prompt_delivery`` matters more than it looks. Windows caps a command line
    at 32,767 chars and a real prompt with codebase context is ~90k, so ``arg``
    fails outright there; and a prompt starting with ``-`` is parsed as a flag.
    ``stdin`` has neither problem. For a CLI that cannot read stdin, ``file``
    writes the prompt beside the transcript and passes a one-line instruction
    to read it — universal, and it keeps the real prompt out of argv.
    """

    id: str = "base"
    label: str = "Base"
    binary_env: str = ""  # env var that overrides the binary path
    default_binary: str = ""
    prompt_delivery: PromptDelivery = "stdin"
    # Can a session be continued by id (`AgentRequest.resume_session`)?
    supports_resume: bool = False
    # Env vars whose PRESENCE means "billed per token via API key" rather than
    # a subscription — the billing guard reads this.
    api_key_env: tuple[str, ...] = ()
    # Extra env vars this CLI needs forwarded (auth tokens it owns).
    passthrough_env: tuple[str, ...] = ()
    # Model ids the studio suggests. Purely UX; anything is accepted.
    suggested_models: tuple[str, ...] = ()
    # Can the CLI spawn subagents from definitions the engine materialises? Without
    # it the owner gets the roles' briefs and does their parts itself.
    native_subagents: bool = False
    # With native subagents: the roster heading that tells the owner how to spawn one
    # in this CLI (None = the Claude Code wording, `subagent_type` set to the role id).
    spawn_hint: str | None = None
    # Can the CLI hold a shell to particular commands (`Bash(swarm:*)`)? A
    # read-only agent depends on it; a CLI that cannot refuses such a session.
    restricts_shell: bool = False
    # "fast" / "strong" → this CLI's model for the tier ("" = the CLI's default).
    tiers: dict[str, str] = {}
    # Can the provider give the session the agent's connectors (its `mcp.json`)? One
    # that cannot refuses an agent that has some, rather than run it without them.
    supports_mcp: bool = False

    def resolve_model(self, model: str) -> str:
        m = (model or "").strip()
        if m in self.tiers:
            return self.tiers[m]
        if m in TIER_OF and TIER_OF[m] in self.tiers and m not in self.suggested_models:
            return self.tiers[TIER_OF[m]]
        return m

    def binary(self) -> str:
        """The configured binary, resolved on PATH. On Windows npm installs CLIs as
        ``.cmd`` wrappers, which a bare name does not start; ``which`` finds them."""
        b = os.getenv(self.binary_env, self.default_binary) if self.binary_env else self.default_binary
        return shutil.which(b) or b

    def refuse(self, request: AgentRequest) -> str | None:
        """A reason this CLI cannot honour the request safely, or None."""
        if not self.supports_mcp and request.mcp_config:
            from firstline.providers import mcp  # noqa: PLC0415

            wanted = mcp.grants(request.mcp_config, request.allowed_tools, request.disallowed_tools, request.permission_mode)
            if wanted:
                return (f"{self.label} cannot give this agent its connectors ({', '.join(g.name for g in wanted)}), so it "
                        "would run without them. Run it on Claude Code, Codex CLI, Copilot CLI or Pi.")
        if not self.restricts_shell and request.permission_mode == "default":
            shells = [t for t in request.allowed_tools if t.split("(", 1)[0] == "Bash"]
            if shells and "Bash" not in shells:
                return (f"{self.label} cannot hold the shell to particular commands ({', '.join(shells)}), so it cannot run "
                        "this read-only agent safely. Run it on Claude Code or Copilot CLI, or give it the plain Bash tool.")
        return None

    # --- hooks -------------------------------------------------------------

    def prepare(self, request: AgentRequest) -> str | None:
        """Work before the CLI starts (files it reads, servers to ask); a reason to refuse, or None."""
        return None

    def session_env(self, request: AgentRequest) -> dict[str, str]:
        """Variables this provider sets for the session, besides the whitelist."""
        return {}

    def notices(self, request: AgentRequest) -> list[str]:
        """What this session will lack that the agent's tools ask for, shown on the run as a warning."""
        return []

    def cleanup(self, request: AgentRequest) -> None:
        """Undo what ``prepare`` left on disk; runs however the session ended."""

    def side_messages(self) -> list[StreamMessage]:
        """Events the CLI does not print but leaves elsewhere (Codex's subagent threads),
        polled while it runs and handled like printed ones."""
        return []

    def argv(self, request: AgentRequest, prompt_arg: str | None) -> list[str]:  # pragma: no cover
        raise NotImplementedError

    def parse_line(self, line: str) -> list[StreamMessage]:  # pragma: no cover
        raise NotImplementedError

    def prepare_team(self, workspace: str, team: list[dict[str, Any]]) -> Callable[[], None]:
        """Materialise subagent definitions the session can spawn; return a cleanup.

        Default: nothing to materialise (the CLI has no subagent concept); the
        owner is told so in its prompt and does the roles' work itself.
        """
        return lambda: None

    def file_instruction(self, path: Path) -> str:
        return (
            f"Read the file `{path}` in full and follow the instructions in it exactly. "
            "It is your complete task; do not ask for clarification."
        )

    # --- run ------------------------------------------------------------------

    def check_installed(self) -> str | None:
        b = self.binary()
        try:
            r = subprocess.run([b, "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=False)
        except (FileNotFoundError, NotADirectoryError, PermissionError, OSError):
            return f"{self.label} CLI is not installed. Expected at: {b}"
        except subprocess.TimeoutExpired:
            return f"{self.label} CLI did not respond to --version. Expected at: {b}"
        if r.returncode != 0:
            return f"{self.label} CLI returned {r.returncode} for --version. Expected at: {b}"
        return None

    def run(
        self,
        request: AgentRequest,
        *,
        on_message: MessageCallback | None = None,
        cancel: threading.Event | None = None,
    ) -> AgentResponse:
        request = replace(request, model=self.resolve_model(request.model))
        try:
            return self._run(request, on_message, cancel)
        finally:
            try:
                self.cleanup(request)
            except Exception:  # noqa: BLE001 — cleanup never masks the outcome
                pass

    def _run(self, request: AgentRequest, on_message: MessageCallback | None,
             cancel: threading.Event | None) -> AgentResponse:
        missing = self.check_installed()
        if missing:
            return AgentResponse(output=missing, success=False, retry_code=RetryCode.NONE)
        refused = self.refuse(request)
        if refused:
            return AgentResponse(output=refused, success=False, retry_code=RetryCode.NONE)
        try:
            refused = self.prepare(request)
        except Exception as exc:  # noqa: BLE001 — a failed preparation refuses, never runs unprepared
            refused = f"{self.label}: could not prepare the session: {exc}"
        if refused:
            return AgentResponse(output=refused, success=False, retry_code=RetryCode.NONE)

        out_path = Path(request.output_file)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        Path(request.working_dir).mkdir(parents=True, exist_ok=True)

        prompt_arg: str | None = None
        stdin_text: str | None = None
        if self.prompt_delivery == "stdin":
            stdin_text = request.prompt
        elif self.prompt_delivery == "arg":
            prompt_arg = request.prompt
        else:
            pfile = out_path.with_suffix(".prompt.txt")
            pfile.write_text(request.prompt, encoding="utf-8")
            prompt_arg = self.file_instruction(pfile)

        messages: list[StreamMessage] = []
        started = time.monotonic()
        procs.contain()  # Windows: sessions end with the engine, however it ends
        try:
            proc = subprocess.Popen(
                self.argv(request, prompt_arg),
                stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=safe_env(self.passthrough_env, {**_connector_env(request), **self.session_env(request), **request.env}),
                cwd=request.working_dir,
                bufsize=1,
                **procs.popen_options(),
            )
        except (OSError, ValueError) as exc:
            return AgentResponse(output=f"Error executing {self.label}: {exc}", success=False, retry_code=RetryCode.EXECUTION_ERROR)
        procs.track(proc)  # stopped with the engine, whatever happens to it

        stderr_chunks: list[str] = []
        line_count = [0]

        def feed() -> None:
            if stdin_text is None or proc.stdin is None:
                return
            try:
                proc.stdin.write(stdin_text)
                proc.stdin.close()
            except (OSError, ValueError):
                pass

        lock = threading.Lock()

        def deliver(parsed: list[StreamMessage]) -> None:
            with lock:
                for m in parsed:
                    messages.append(m)
                    if on_message is not None:
                        try:
                            on_message(m)
                        except Exception:  # noqa: BLE001
                            pass

        def side() -> None:
            try:
                extra = self.side_messages()
            except Exception:  # noqa: BLE001 — a side channel never breaks the session
                extra = []
            if extra:
                deliver(extra)

        def read_out() -> None:
            assert proc.stdout is not None
            with open(out_path, "w", encoding="utf-8", errors="replace") as sink:
                for line in proc.stdout:
                    sink.write(line)
                    sink.flush()
                    line_count[0] += 1
                    stripped = line.rstrip("\n")
                    if not stripped.strip():
                        continue
                    try:
                        parsed = self.parse_line(stripped)
                    except Exception:  # noqa: BLE001 — a bad line is never fatal
                        parsed = [StreamMessage(kind="raw", text=stripped)]
                    deliver(parsed)

        def read_err() -> None:
            assert proc.stderr is not None
            for line in proc.stderr:
                stderr_chunks.append(line)

        threads = [threading.Thread(target=t, daemon=True) for t in (feed, read_out, read_err)]
        for t in threads:
            t.start()

        timed_out = cancelled = False
        deadline = started + request.timeout_s
        ticks = 0
        while proc.poll() is None:
            if cancel is not None and cancel.is_set():
                cancelled = True
                procs.stop(proc)  # the session and everything it started
                break
            if time.monotonic() > deadline:
                timed_out = True
                procs.stop(proc)
                break
            time.sleep(0.25)
            ticks += 1
            if ticks % 4 == 0:
                side()
        for t in threads:
            t.join(timeout=10)
        procs.untrack(proc)
        side()  # what finished in the last moments

        spawn = SpawnResult(
            exit_code=proc.returncode, stderr="".join(stderr_chunks).strip(), timed_out=timed_out,
            cancelled=cancelled, duration_s=time.monotonic() - started, lines=line_count[0],
        )
        return self.finalize(request, messages, spawn)

    # --- outcome shaping ------------------------------------------------------

    def finalize(self, request: AgentRequest, messages: list[StreamMessage], spawn: SpawnResult) -> AgentResponse:
        """Default classification; providers with richer result messages override."""
        if spawn.cancelled:
            # Keep the session id: a session stopped to wait for the person is resumed later.
            sid = next((m.session_id for m in messages if m.session_id), None)
            return AgentResponse(output="cancelled", success=False, session_id=sid, retry_code=RetryCode.CANCELLED, stderr=spawn.stderr, duration_s=spawn.duration_s)
        if spawn.timed_out:
            return AgentResponse(output=f"{self.label} timed out after {request.timeout_s}s", success=False, retry_code=RetryCode.TIMEOUT_ERROR, stderr=spawn.stderr, duration_s=spawn.duration_s)

        result = next((m for m in reversed(messages) if m.kind == "result"), None)
        usage = Usage()
        for m in messages:
            if m.usage:
                usage.add(m.usage)
        session = next((m.session_id for m in messages if m.session_id), None)
        last_text = next((m.text for m in reversed(messages) if m.kind == "text" and m.text.strip()), "")

        if spawn.exit_code not in (0, None):
            reason = (result.text if result and result.is_error else "") or _error_hint(messages) or spawn.stderr or f"exit code {spawn.exit_code}"
            return AgentResponse(output=truncate(f"{self.label} error: {reason}"), success=False, session_id=session, retry_code=RetryCode.CLI_ERROR, usage=usage, stderr=spawn.stderr, exit_code=spawn.exit_code, duration_s=spawn.duration_s)
        if result is not None and result.is_error:
            return AgentResponse(output=truncate(result.text or "agent reported an error"), success=False, session_id=session, retry_code=RetryCode.ERROR_DURING_EXECUTION, usage=usage, stderr=spawn.stderr, exit_code=spawn.exit_code, duration_s=spawn.duration_s)
        final_text = (result.text if result and result.text else last_text) or ""
        if not final_text and not messages:
            return AgentResponse(output=f"{self.label} produced no output", success=False, session_id=session, retry_code=RetryCode.NONE, usage=usage, stderr=spawn.stderr, exit_code=spawn.exit_code, duration_s=spawn.duration_s)
        return AgentResponse(output=final_text, success=True, session_id=session, retry_code=RetryCode.NONE, usage=usage, stderr=spawn.stderr, exit_code=spawn.exit_code, duration_s=spawn.duration_s)


def _connector_env(request: AgentRequest) -> dict[str, str]:
    """The variables the agent's connectors reference, forwarded on every CLI alike."""
    if not request.mcp_config:
        return {}
    from firstline.providers import mcp  # noqa: PLC0415

    return mcp.env_for(request.mcp_config)


def _error_hint(messages: list[StreamMessage]) -> str | None:
    for m in reversed(messages[-8:]):
        if m.kind == "text" and m.text and ("error" in m.text.lower() or "failed" in m.text.lower()):
            return m.text[:500]
    return None


def truncate(text: str, max_length: int = 800) -> str:
    return text if len(text) <= max_length else text[: max_length - 15] + "... (truncated)"


def try_json(line: str) -> dict[str, Any] | None:
    s = line.strip()
    if not (s.startswith("{") and s.endswith("}")):
        return None
    try:
        data = json.loads(s)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def brief(value: Any, limit: int = 300) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str) if not isinstance(value, str) else value
    return text if len(text) <= limit else text[:limit] + "…"
