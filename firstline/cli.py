"""``firstline serve`` — run the system and its dashboard.
``firstline demo-init`` — (re)create the demo repos without starting the server.
``firstline doctor`` — run every agent role on each coding-agent CLI and check they all behave the same."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="firstline")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run ingest, triage, board, fixer and the dashboard")
    s.add_argument("-c", "--config", default="firstline.yaml")
    s.add_argument("--host")
    s.add_argument("--port", type=int)
    d = sub.add_parser("demo-init", help="create the demo repos in the workspace")
    d.add_argument("-c", "--config", default="firstline.yaml")
    d.add_argument("--force", action="store_true", help="recreate them from scratch")
    k = sub.add_parser("doctor", help="probe the judge, explore, fixer and chat agents on each coding-agent CLI")
    k.add_argument("-c", "--config", default="firstline.yaml")
    k.add_argument("providers", nargs="*", default=["claude", "codex", "copilot"], help="CLIs to probe")
    k.add_argument("--only", nargs="*", choices=["judge", "explore", "fix", "chat"], help="just these probes")
    k.add_argument("--keep", action="store_true", help="keep the probe folders and transcripts")
    args = ap.parse_args(argv)

    from dotenv import load_dotenv

    from firstline.config import load

    cfg_path = Path(args.config)
    if not cfg_path.exists():
        print(f"config not found: {cfg_path.resolve()}", file=sys.stderr)
        return 2
    load_dotenv(cfg_path.resolve().parent / ".env")
    cfg = load(cfg_path)

    if args.cmd == "demo-init":
        from firstline.demo.generator import init_repos

        for name, path in init_repos(cfg.workspace_dir, force=args.force).items():
            print(f"{name}: {path}")
        return 0

    if args.cmd == "doctor":
        from firstline import doctor, providers

        providers.load_custom(cfg.root)
        print(f"Probing {', '.join(args.providers)} (a few minutes; it uses a little of each subscription)...")
        reports = doctor.run(args.providers, cfg.workspace_dir / "doctor", args.only, args.keep)
        doctor.print_reports(reports)
        return 0 if all(r.ok for r in reports) else 1

    import uvicorn

    from firstline.server import create_app

    if cfg.demo.enabled:
        from firstline.demo.generator import init_repos

        init_repos(cfg.workspace_dir)  # repos must exist before the fixer looks for them
    host, port = args.host or cfg.server.host, args.port or cfg.server.port
    print(f"firstline dashboard: http://{host}:{port}")
    uvicorn.run(create_app(cfg), host=host, port=port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
