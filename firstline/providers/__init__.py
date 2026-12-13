"""Provider registry: built-ins plus ``custom`` providers declared in YAML.

Custom providers are read from ``<library>/providers.yaml`` (shared by every
harness) and from a harness's own ``providers:`` section, harness winning on a
name clash. Resolution is by id; unknown ids fail loudly at validate time, not
thirty minutes into a run.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from firstline.providers.base import AgentRequest, AgentResponse, CliProvider, RetryCode, StreamMessage, Usage, withhold
from firstline.providers.claude import ClaudeProvider
from firstline.providers.codex import CodexProvider
from firstline.providers.copilot import CopilotProvider
from firstline.providers.custom import CustomProvider
from firstline.providers.pi import PiProvider

__all__ = [
    "AgentRequest", "AgentResponse", "CliProvider", "RetryCode", "StreamMessage", "Usage",
    "BUILTIN", "get_provider", "list_providers", "load_custom", "withhold",
]

BUILTIN: dict[str, type[CliProvider]] = {
    ClaudeProvider.id: ClaudeProvider,
    CodexProvider.id: CodexProvider,
    CopilotProvider.id: CopilotProvider,
    PiProvider.id: PiProvider,
}

_custom: dict[str, dict[str, Any]] = {}


def load_custom(library_root: str | Path | None = None, harness_section: dict[str, Any] | None = None) -> None:
    """(Re)load custom provider definitions. Safe to call repeatedly."""
    _custom.clear()
    if library_root:
        p = Path(library_root) / "providers.yaml"
        if p.exists():
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            for pid, cfg in (data.get("providers") or data or {}).items():
                if isinstance(cfg, dict):
                    _custom[str(pid)] = cfg
    for pid, cfg in (harness_section or {}).items():
        if isinstance(cfg, dict):
            _custom[str(pid)] = cfg


def get_provider(provider_id: str) -> CliProvider:
    if provider_id in _custom:
        return CustomProvider(provider_id, _custom[provider_id])
    cls = BUILTIN.get(provider_id)
    if cls is None:
        raise KeyError(
            f"unknown provider {provider_id!r} — built-ins: {sorted(BUILTIN)}; "
            f"custom: {sorted(_custom)}"
        )
    return cls()


def list_providers() -> list[dict[str, Any]]:
    out = []
    for pid, cls in BUILTIN.items():
        inst = cls()
        out.append({
            "id": pid, "label": inst.label, "binary": inst.binary(), "builtin": True,
            "prompt_delivery": inst.prompt_delivery, "api_key_env": list(inst.api_key_env),
            "suggested_models": list(inst.suggested_models), "installed": inst.check_installed() is None,
        })
    for pid, cfg in _custom.items():
        inst = CustomProvider(pid, cfg)
        out.append({
            "id": pid, "label": inst.label, "binary": inst.binary(), "builtin": False,
            "prompt_delivery": inst.prompt_delivery, "api_key_env": list(inst.api_key_env),
            "suggested_models": list(inst.suggested_models), "installed": inst.check_installed() is None,
        })
    return out
