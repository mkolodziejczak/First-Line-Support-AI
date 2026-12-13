"""A stand-in coding-agent CLI for tests: reads the prompt on stdin and does what a real
agent would be asked to — write the explore map, or fix the demo shop's division by zero
and write the report and result files."""

import json
import re
import sys
from pathlib import Path

prompt = sys.stdin.read()

if "first-line support agent for the project" in prompt or "The developer asks:" in prompt:
    m = re.search(r"the only place you may write: (.+)", prompt)
    if m:  # first turn: knows where memory is; save a note like a real agent would
        memdir = Path(m.group(1).strip())
        tid = re.search(r"about ticket #(\d+)", prompt).group(1)
        with (memdir / "tickets" / f"T{tid}.notes.md").open("a") as fh:
            fh.write("- developer confirmed empty carts can reach checkout\n")
        print(f"Ticket #{tid}: the fix guards units == 0. Saved a note to memory.")
    else:
        print("Follow-up answered from the resumed session.")
    sys.exit(0)

if "codebase cartographer" in prompt:
    sha = re.search(r"- Commit: (\w+)", prompt).group(1)
    out = Path(re.search(r"- Output directory: (.+)", prompt).group(1).strip())
    out.mkdir(parents=True, exist_ok=True)
    meta = f"<!-- explore-meta: sha={sha} partition=global paths=** -->\n"
    (out / "REPO_MAP.md").write_text(meta + "# Repo Map — fake\n## shop/\n  shop/pricing.py: total_cents\n")
    (out / "ARCHITECTURE.md").write_text(meta + "# Architecture — fake\n")
    print("EXPLORE DONE")
    sys.exit(0)

workdir = Path(re.search(r"- Working directory: (.+?) — ", prompt).group(1))
report = Path(re.search(r"# Report — write to (.+)", prompt).group(1).strip())
result = Path(re.search(r"# Result — write to (.+)", prompt).group(1).strip())

if "Triage thinks this is an infrastructure problem" in prompt:
    # Checked the code: the gateway client already has a timeout and the caller reports the failure.
    report.write_text("## Summary\nThe gateway is down; the code handles it correctly.\n")
    result.write_text(json.dumps({"status": "no_code_change", "summary": "the payment gateway was unreachable; the code already times out and reports it",
                                  "root_cause": "pay.example.net outage", "ops_recommendation": "check the gateway status page and alert on its health",
                                  "files_changed": [], "tests": "n/a", "confidence": 0.8}))
    print("FIX DONE")
    sys.exit(0)
assert "REPO_MAP.md (tier 0)" in prompt, "the fix prompt must carry the map"

pricing = workdir / "shop" / "pricing.py"
src = pricing.read_text()
pricing.write_text(src.replace("    return total_cents(order) // units",
                               "    if units == 0:\n        return 0\n    return total_cents(order) // units"))
report.write_text("## Summary\nGuarded the empty-cart division.\n")
result.write_text(json.dumps({"status": "fixed", "summary": "guard units == 0", "root_cause": "empty cart",
                              "files_changed": ["shop/pricing.py"], "tests": "ok", "confidence": 0.9,
                              "related_risks": "shop/checkout.py:14 divides too",
                              "learnings": ["Orders can reach checkout with an empty cart"]}))
assert "# Project memory" in prompt, "the fix prompt must carry the project memory"
print("FIX DONE")
