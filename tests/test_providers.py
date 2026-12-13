"""Every agent role maps onto Claude Code, Codex CLI and Copilot CLI with the same limits."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from firstline.chat import CHAT_DENIED, CHAT_TOOLS
from firstline.config import Config, ProjectConfig
from firstline.fixer.runner import _FIX_TOOLS, _FORBIDDEN
from firstline.providers import AgentRequest, get_provider
from firstline.providers import base
from firstline.providers.limits import denied_commands

CLIS = ("claude", "codex", "copilot")


def _req(tmp: Path, **kw) -> AgentRequest:
    return AgentRequest(prompt="x", model=kw.pop("model", ""), working_dir=str(tmp), output_file=str(tmp / "t.jsonl"),
                        permission_mode="default", **kw)


class Tiers(unittest.TestCase):
    def test_every_cli_has_both_tiers(self) -> None:
        for cli in CLIS:
            p = get_provider(cli)
            self.assertTrue(p.resolve_model("fast"), cli)
            self.assertTrue(p.resolve_model("strong"), cli)

    def test_claude_names_are_tiers_elsewhere(self) -> None:
        self.assertEqual(get_provider("codex").resolve_model("haiku"), get_provider("codex").resolve_model("fast"))
        self.assertEqual(get_provider("copilot").resolve_model("sonnet"), "auto:intelligence")
        self.assertEqual(get_provider("claude").resolve_model("haiku"), "haiku")
        self.assertEqual(get_provider("codex").resolve_model("gpt-6-astra"), "gpt-6-astra")

    def test_copilot_tier_is_auto_routing(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            argv = get_provider("copilot").argv(_req(Path(d), model="auto:efficiency"), "p")
        i = argv.index("--model")
        self.assertEqual(argv[i:i + 4], ["--model", "auto", "--auto-tier", "efficiency"])

    def test_agent_setting_reaches_every_role(self) -> None:
        cfg = Config(agent="codex", projects=[ProjectConfig(id="p", repo=".")])
        self.assertEqual((cfg.triage.judge.provider, cfg.fixer.provider), ("codex", "codex"))
        self.assertEqual(Config(agent="codex", fixer={"provider": "copilot"}).fixer.provider, "copilot")


class FixerLimits(unittest.TestCase):
    def test_denied_commands(self) -> None:
        self.assertIn(["git", "push"], denied_commands(_FORBIDDEN))
        self.assertIn(["gh"], denied_commands(_FORBIDDEN))
        self.assertNotIn(["WebFetch"], denied_commands(_FORBIDDEN))

    def test_claude_and_copilot_deny_the_commands(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            req = _req(Path(d), allowed_tools=_FIX_TOOLS, disallowed_tools=_FORBIDDEN)
            claude = " ".join(get_provider("claude").argv(req, None))
            cp = get_provider("copilot")
            cp.prepare(req)
            copilot = " ".join(cp.argv(req, "p"))
        self.assertIn("Bash(git push:*)", claude)
        self.assertIn("shell(git push:*)", copilot)
        self.assertIn("shell(gh:*)", copilot)

    def test_codex_gets_rules_and_cleans_them(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            req = _req(Path(d), allowed_tools=_FIX_TOOLS, disallowed_tools=_FORBIDDEN, writable_dirs=[str(Path(d) / "run")])
            cx = get_provider("codex")
            cx.prepare(req)
            rules = Path(d) / ".codex" / "rules" / "firstline.rules"
            text = rules.read_text(encoding="utf-8")
            argv = " ".join(cx.argv(req, None))
            self.assertIn('["git", "push"]', text)
            self.assertIn('decision = "forbidden"', text)
            self.assertIn("trust_level", argv)
            self.assertIn("network_access=true", argv)  # a shell like the others'
            cx.cleanup(req)
            self.assertFalse((Path(d) / ".codex").exists())

    def test_codex_without_a_shell_writes_no_rules(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            cx = get_provider("codex")
            cx.prepare(_req(Path(d), allowed_tools=CHAT_TOOLS, disallowed_tools=CHAT_DENIED))
            self.assertFalse((Path(d) / ".codex").exists())


class ChatLimits(unittest.TestCase):
    def test_repo_is_readable_not_writable(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "repo"
            req = _req(Path(d), allowed_tools=CHAT_TOOLS, disallowed_tools=CHAT_DENIED, writable_dirs=[d],
                       readable_dirs=[str(repo)])
            claude = get_provider("claude").argv(req, None)
            cp = get_provider("copilot")
            cp.prepare(req)
            copilot = cp.argv(req, "p")
        self.assertIn(str(repo), claude)  # --add-dir, while the Edit rules name only the notes folder
        self.assertFalse(any(str(repo.resolve().as_posix()).lower() in a.lower() for a in claude if a.startswith("Edit(")))
        self.assertIn(str(repo), copilot)
        self.assertTrue(any(f"write({repo.resolve()})" in a for a in copilot))


class Secrets(unittest.TestCase):
    def test_withheld_value_never_reaches_a_session(self) -> None:
        os.environ["GH_TOKEN"] = "ghp_testsecret123"
        try:
            base.withhold("ghp_testsecret123")
            env = base.safe_env(get_provider("copilot").passthrough_env)
            self.assertNotIn("ghp_testsecret123", env.values())
        finally:
            del os.environ["GH_TOKEN"]
            base._WITHHELD.discard("ghp_testsecret123")


if __name__ == "__main__":
    unittest.main()
