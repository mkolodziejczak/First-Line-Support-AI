"""Configuration: one YAML file (``firstline.yaml``) describing projects, their log
sources and repos, the triage tiers and the fixer.

Relative paths are resolved against the directory of the config file, so the
whole setup can be moved as one folder.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator


class SourceConfig(BaseModel):
    """Where a project's logs come from. ``http`` sources need no settings: anything
    POSTed to ``/api/ingest`` naming the project lands here."""

    type: Literal["file", "http"] = "file"
    path: str = ""  # file: a path or a glob
    name: str = ""  # shown in the UI; defaults to the file name
    from_start: bool = False  # file: read existing content too, not only new lines


class ProjectConfig(BaseModel):
    id: str
    name: str = ""
    # A git URL (cloned into the workspace) or a local path to an existing clone.
    repo: str
    base_branch: str = "main"
    sources: list[SourceConfig] = Field(default_factory=list)
    # Shown to the fixer so it can verify its change; free-form shell.
    test_command: str = ""
    # Hints for the triage judge and the fixer ("Django 5 app; payments live in billing/").
    description: str = ""
    # Per-project overrides of the fixer's coding agent.
    provider: str = ""
    model: str = ""
    auto_fix: bool | None = None
    # An existing Explore output for this repo (e.g. AIFramework's explored/<name>/ with
    # REPO_MAP.md + ARCHITECTURE.md). Used as the fixer's map instead of making one.
    explored_dir: str = ""
    # Lines matching these regexes are settled by rule, never sent to a model.
    ignore_patterns: list[str] = Field(default_factory=list)
    error_patterns: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _defaults(self) -> ProjectConfig:
        if not self.name:
            self.name = self.id
        return self


class JudgeConfig(BaseModel):
    """The last triage tier, asked only about templates nothing cheaper could settle.

    ``cli``: a coding-agent CLI on your subscription (``claude -p``, ``codex exec`` …).
    ``systemone``: an HTTP decision model (Jev, Decision-1, a local SystemOne server).
    ``none``: no judge; unsettled lines fall back to the rules' best guess.
    """

    type: Literal["cli", "systemone", "none"] = "cli"
    provider: str = ""  # "" = the top-level `agent`
    # A tier ("fast" / "strong", each CLI's own model for it) or a model the CLI knows.
    model: str = "fast"
    batch_size: int = 12
    max_wait_s: float = 4.0  # flush a partial batch after this long
    # "Is this the same issue as ticket #N?" is rare and harder than classifying a line, so it
    # may use a stronger model ("" = same as `model`).
    same_issue_model: str = "strong"
    same_issue_threshold: float = 0.8  # confidence needed to merge
    timeout_s: int = 180
    # systemone
    url: str = ""
    api_key_env: str = ""


class ModelConfig(BaseModel):
    """The local discriminative model between the rules and the judge."""

    min_samples: int = 25  # labels seen before its predictions are trusted at all
    confidence: float = 0.9  # probability needed to settle a line without the judge


class TriageConfig(BaseModel):
    # Extra rule packs (YAML files or directories) on top of the built-ins in
    # firstline/triage/rulepacks/: new languages, or more types/patterns for existing ones.
    rule_packs: list[str] = Field(default_factory=list)
    judge: JudgeConfig = Field(default_factory=JudgeConfig)
    model: ModelConfig = Field(default_factory=ModelConfig)


class FixerConfig(BaseModel):
    provider: str = ""  # "" = the top-level `agent`
    model: str = ""  # "" = the CLI's own default
    max_concurrent: int = 1
    auto_fix: bool = True
    # Errors triage calls "infrastructure" go to the fixer too: with the code in front of it, the
    # agent decides whether the code should handle the failure better or the fix belongs to ops.
    investigate_infra: bool = True
    timeout_min: int = 45
    # Commit identity for fix commits (the system commits; agents never do).
    git_name: str = "firstline-bot"
    git_email: str = "firstline-bot@users.noreply.github.com"
    # Explore map: re-explore from scratch when more files than this changed since the
    # map was made; fewer get an incremental update.
    explore_incremental_max_files: int = 40


class ChatConfig(BaseModel):
    """The agent you talk to in an inbox thread. Empty = the project's / fixer's coding agent."""

    provider: str = ""
    model: str = ""
    timeout_s: int = 600


class GithubConfig(BaseModel):
    token_env: str = "GITHUB_TOKEN"
    push: bool = True  # push fix branches when the repo has a GitHub remote
    draft: bool = False

    def token(self) -> str:
        return os.environ.get(self.token_env, "").strip()


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8420


class DemoConfig(BaseModel):
    enabled: bool = False
    rate: float = 3.0  # log lines per second, roughly


class Config(BaseModel):
    workspace: str = "workspace"
    # The coding-agent CLI every agent runs on (judge, fixer, chat) unless a section names its own:
    # claude | codex | copilot | pi | a custom one from providers.yaml.
    agent: str = "claude"
    server: ServerConfig = Field(default_factory=ServerConfig)
    triage: TriageConfig = Field(default_factory=TriageConfig)
    fixer: FixerConfig = Field(default_factory=FixerConfig)
    chat: ChatConfig = Field(default_factory=ChatConfig)
    github: GithubConfig = Field(default_factory=GithubConfig)
    demo: DemoConfig = Field(default_factory=DemoConfig)
    projects: list[ProjectConfig] = Field(default_factory=list)

    # Set by ``load``: the directory relative paths are resolved against.
    root: Path = Field(default_factory=Path.cwd, exclude=True)

    @model_validator(mode="after")
    def _agents(self) -> Config:
        self.triage.judge.provider = self.triage.judge.provider or self.agent
        self.fixer.provider = self.fixer.provider or self.agent
        return self

    def path(self, p: str) -> Path:
        q = Path(os.path.expandvars(os.path.expanduser(p)))
        return q if q.is_absolute() else (self.root / q).resolve()

    @property
    def workspace_dir(self) -> Path:
        return self.path(self.workspace)

    def project(self, project_id: str) -> ProjectConfig | None:
        return next((p for p in self.projects if p.id == project_id), None)

    def auto_fix(self, project: ProjectConfig) -> bool:
        return self.fixer.auto_fix if project.auto_fix is None else project.auto_fix


def load(path: str | Path) -> Config:
    p = Path(path).resolve()
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    cfg = Config.model_validate(data)
    cfg.root = p.parent
    ids = [x.id for x in cfg.projects]
    if len(ids) != len(set(ids)):
        raise ValueError(f"duplicate project ids in {p}: {ids}")
    return cfg
