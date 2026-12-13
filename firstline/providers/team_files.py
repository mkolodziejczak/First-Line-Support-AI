"""Materialise a playbook team as agent-definition files a CLI reads natively.

Each CLI has its own place and format for subagent definitions:

    Claude Code   <workspace>/.claude/agents/<id>.md        frontmatter + prose
    Pi            <workspace>/.pi/agents/<id>.md            frontmatter + prose (subagent extension)
    Copilot CLI   <workspace>/.github/agents/<id>.agent.md  frontmatter + prose
    Codex CLI     <workspace>/.codex/agents/<id>.toml       name, description, developer_instructions

The files exist only for the duration of one session and are removed afterwards
(a file the user already had with the same name is never overwritten, and a
directory we created is removed if we leave it empty).

Why files and not a ``--agents`` flag: Windows caps argv at 32k characters and
six real briefs are several times that.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

_FRONTMATTER_RE = re.compile(r"\A---\s*\n.*?\n---\s*\n", re.DOTALL)
PREFIX = "swarm__"

# role dict -> (file suffix, file text)
Renderer = Callable[[dict[str, Any]], str]


def _clean(text: str) -> str:
    return _FRONTMATTER_RE.sub("", text, count=1).strip()


def markdown_agent(*, tools: Callable[[list[str]], list[str]] | None = None, tools_as_list: bool = False,
                   model_field: bool = True, max_body: int | None = None) -> Renderer:
    """Frontmatter-plus-prose, the shape Claude Code, Pi and Copilot share. ``tools``
    translates the role's tool names into the CLI's own; ``tools_as_list`` writes a
    YAML list (Copilot) instead of a comma list (Claude, Pi)."""

    def render(role: dict[str, Any]) -> str:
        rid = str(role["id"])
        fm = [f"name: {rid}", f"description: {_one_line(role.get('description') or rid)}"]
        names = [t for t in (role.get("tools") or []) if t != "Agent"]
        if tools is not None:
            names = list(dict.fromkeys(tools(names)))
        if names:
            fm.append("tools: " + ("[" + ", ".join(f'"{t}"' for t in names) + "]" if tools_as_list else ", ".join(names)))
        if model_field and role.get("model"):
            fm.append(f"model: {role['model']}")
        body = _clean(str(role.get("instructions") or ""))
        if max_body and len(body) > max_body:
            body = body[: max_body - 80].rstrip() + "\n\n(brief shortened to fit this CLI's limit)"
        return "---\n" + "\n".join(fm) + "\n---\n\n" + body + "\n"

    return render


def codex_agent(role: dict[str, Any]) -> str:
    """A Codex custom agent: one TOML file, named by its ``name`` field."""
    rid = str(role["id"])
    body = _clean(str(role.get("instructions") or ""))
    if "'''" in body:
        instructions = '"""\n' + body.replace("\\", "\\\\").replace('"""', '\\"\\"\\"') + '\n"""'
    else:
        instructions = "'''\n" + body + "\n'''"  # a literal string: backslashes and quotes stay as written
    desc = " ".join(str(role.get("description") or rid).split()).replace("\\", "\\\\").replace('"', '\\"')[:200]
    return f'name = "{rid}"\ndescription = "{desc}"\ndeveloper_instructions = {instructions}\n'


def write_team(workspace: str, subdir: str, team: list[dict[str, Any]], *, model_field: bool = True,
               suffix: str = ".md", render: Renderer | None = None) -> Callable[[], None]:
    render = render or markdown_agent(model_field=model_field)
    root = Path(workspace) / subdir
    created_dirs: list[Path] = []
    p = root
    while not p.exists():
        created_dirs.append(p)
        p = p.parent
    root.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for role in team:
        rid = str(role["id"])
        # Never shadow a user's own agent of the same name.
        if any(_stem(f, suffix) == rid or _name_of(f) == rid for f in root.glob(f"*{suffix}")):
            continue
        path = root / f"{PREFIX}{rid}{suffix}"
        path.write_text(render(role), encoding="utf-8")
        written.append(path)

    def cleanup() -> None:
        for f in written:
            try:
                f.unlink()
            except OSError:
                pass
        for d in created_dirs:
            try:
                d.rmdir()  # only if empty
            except OSError:
                pass

    return cleanup


def _stem(path: Path, suffix: str) -> str:
    return path.name[: -len(suffix)] if path.name.endswith(suffix) else path.stem


def _name_of(path: Path) -> str | None:
    try:
        head = path.read_text(encoding="utf-8", errors="replace")[:400]
    except OSError:
        return None
    m = re.search(r"""^name\s*[:=]\s*["']?([\w.-]+)""", head, re.MULTILINE)
    return m.group(1) if m else None


def _one_line(text: str) -> str:
    line = " ".join(str(text).split())
    line = line.replace('"', "'")
    return f'"{line[:200]}"'
