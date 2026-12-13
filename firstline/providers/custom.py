"""A provider declared in configuration — no Python required for a new CLI.

In a harness (or the global ``providers.yaml`` in the library root)::

    providers:
      aider:
        label: Aider
        binary: aider
        prompt_delivery: file           # stdin | arg | file
        argv: ["{binary}", "--yes", "--model", "{model}", "--message", "{prompt}"]
        parser: text                    # text | jsonl_claude | jsonl_codex | jsonl_generic
        api_key_env: [OPENAI_API_KEY, ANTHROPIC_API_KEY]
        passthrough_env: []
        restricts_shell: false          # true only if it enforces rules like Bash(swarm:*)
        native_subagents: false         # true if it spawns subagents from .claude/agents-style files
        tool_patterns:                  # text parser only — regexes that lift tool activity
          Bash: '^\\s*\\$ (.+)$'
          Edit: '^Applied edit to (.+)$'

``argv`` templates get ``{binary}``, ``{model}``, ``{prompt}`` (the prompt or
the file instruction, depending on delivery), ``{workdir}``, ``{permission}``.
"""

from __future__ import annotations

import re
from typing import Any

from firstline.providers.base import AgentRequest, CliProvider, StreamMessage, Usage, try_json


class CustomProvider(CliProvider):
    def __init__(self, provider_id: str, cfg: dict[str, Any]) -> None:
        self.id = provider_id
        self.label = str(cfg.get("label") or provider_id)
        self.default_binary = str(cfg.get("binary") or provider_id)
        self.binary_env = str(cfg.get("binary_env") or f"{provider_id.upper()}_PATH")
        self.prompt_delivery = cfg.get("prompt_delivery", "stdin")  # type: ignore[assignment]
        self.api_key_env = tuple(cfg.get("api_key_env") or ())
        self.passthrough_env = tuple(cfg.get("passthrough_env") or ())
        self.suggested_models = tuple(cfg.get("suggested_models") or ())
        self._argv = list(cfg.get("argv") or ["{binary}", "{prompt}"])
        self._parser = str(cfg.get("parser") or "text")
        self._tool_patterns = {k: re.compile(v, re.MULTILINE) for k, v in (cfg.get("tool_patterns") or {}).items()}
        self._permission_flags: dict[str, list[str]] = cfg.get("permission_flags") or {}
        # Optional argv used instead of `argv` when continuing a session; `{session}`
        # is the id the parser reported. Absent = the CLI cannot resume.
        self._resume_argv: list[str] = list(cfg.get("resume_argv") or [])
        self.supports_resume = bool(self._resume_argv)
        # Say so only if the CLI really holds a shell to `Bash(cmd:*)`-style rules:
        # otherwise a read-only agent is refused on it rather than run unrestricted.
        self.restricts_shell = bool(cfg.get("restricts_shell", False))
        self.native_subagents = bool(cfg.get("native_subagents", False))

    def argv(self, request: AgentRequest, prompt_arg: str | None) -> list[str]:
        vals = {
            "binary": self.binary(),
            "model": request.model,
            "prompt": prompt_arg or "",
            "workdir": request.working_dir,
            "permission": " ".join(self._permission_flags.get(request.permission_mode, [])),
            "session": request.resume_session or "",
        }
        out: list[str] = []
        for tpl in (self._resume_argv if request.resume_session and self._resume_argv else self._argv):
            if tpl == "{permission}":
                out += self._permission_flags.get(request.permission_mode, [])
                continue
            try:
                out.append(tpl.format(**vals))
            except (KeyError, IndexError):
                out.append(tpl)
        return [a for a in out if a != ""] + request.extra_args

    def parse_line(self, line: str) -> list[StreamMessage]:
        if self._parser == "jsonl_claude":
            from firstline.providers.claude import parse_claude_line

            return parse_claude_line(line)
        if self._parser == "jsonl_codex":
            from firstline.providers.codex import CodexProvider

            return CodexProvider().parse_line(line)
        if self._parser == "jsonl_generic":
            return _generic_json(line)
        for tool, pat in self._tool_patterns.items():
            m = pat.search(line)
            if m:
                return [StreamMessage(kind="tool_use", tool=tool, input={"arg": (m.group(1) if m.groups() else line).strip()})]
        return [StreamMessage(kind="text", text=line)]


def _generic_json(line: str) -> list[StreamMessage]:
    """Best-effort mapping for an unknown JSONL dialect: look for the usual keys."""
    data = try_json(line)
    if data is None:
        return [StreamMessage(kind="text", text=line)]
    t = str(data.get("type") or data.get("event") or data.get("kind") or "").lower()
    text = data.get("text") or data.get("content") or data.get("message")
    if isinstance(text, dict):
        text = text.get("text") or text.get("content")
    if "tool" in t and ("result" in t or "output" in t):
        return [StreamMessage(kind="tool_result", tool=data.get("name") or data.get("tool"), tool_id=data.get("id"), output=str(data.get("output") or data.get("result") or text or ""), is_error=bool(data.get("is_error") or data.get("error")), raw=data)]
    if "tool" in t or "call" in t or "command" in t:
        return [StreamMessage(kind="tool_use", tool=str(data.get("name") or data.get("tool") or "tool"), tool_id=data.get("id"), input=data.get("arguments") or data.get("input") or data.get("command"), raw=data)]
    if "usage" in data or t in ("result", "done", "complete", "completed", "final"):
        u = data.get("usage") or {}
        return [StreamMessage(kind="result", text=str(text or ""), is_error=bool(data.get("is_error") or data.get("error")), usage=Usage(input_tokens=int(u.get("input_tokens", 0) or 0), output_tokens=int(u.get("output_tokens", 0) or 0), cost_usd=float(data.get("cost_usd") or data.get("total_cost_usd") or 0)), raw=data)]
    if text:
        return [StreamMessage(kind="text", text=str(text), raw=data)]
    return [StreamMessage(kind="raw", text=line, raw=data)]
