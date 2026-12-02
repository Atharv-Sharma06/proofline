#!/usr/bin/env python3
"""Use a headless Claude Code process as a reviewer for `hindsight review`.

    hindsight review --run runs/x \\
        --reviewer 'cmd:claude-cli-haiku=python3 tools/claude_cli_reviewer.py haiku'

This is a local pilot surface, not a hosted review product: one fresh agent per
pull request, the prompt in tools/review_prompt.md, a spending cap per review.
It exists so that the pipeline can be exercised on a real reviewer without a
GitHub App. Its cost is reported; it is not free.

The agent has a shell in the checkout and uses it: in the pilot it ran code to
test its own hypotheses. The tool lists below are a request, and whether they
are enforced depends on the permission mode of the machine. Do not rely on
them for blinding; run tools/audit_cli_sessions.py afterwards instead.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

TOOLS = "Read,Grep,Glob,Bash(git diff:*),Bash(git show:*),Bash(git log:*),Bash(git grep:*)"
BLOCKED = "WebFetch,WebSearch,Agent,Task,Write,Edit,NotebookEdit"


def main() -> int:
    model = sys.argv[1] if len(sys.argv) > 1 else "haiku"
    budget = sys.argv[2] if len(sys.argv) > 2 else "0.60"
    template = (Path(__file__).parent / "review_prompt.md").read_text()
    prompt = template.format(
        title=os.environ["HINDSIGHT_TITLE"],
        body=Path(os.environ["HINDSIGHT_BODY_FILE"]).read_text().strip() or "(none)",
        base=os.environ["HINDSIGHT_BASE"],
        head=os.environ["HINDSIGHT_HEAD"],
    )
    proc = subprocess.run(
        [
            "claude",
            "-p",
            prompt,
            "--model",
            model,
            "--output-format",
            "json",
            "--allowedTools",
            TOOLS,
            "--disallowedTools",
            BLOCKED,
            "--strict-mcp-config",
            "--max-budget-usd",
            budget,
        ],
        capture_output=True,
        text=True,
    )
    try:
        envelope = json.loads(proc.stdout)
    except json.JSONDecodeError:
        sys.stderr.write(proc.stderr[-500:] or proc.stdout[-500:])
        return 1
    text = envelope.get("result") or ""
    start, end = text.find('{"findings"'), text.rfind("}")
    if start == -1:
        start = text.find("{")
    try:
        payload = json.loads(text[start : end + 1])
    except (json.JSONDecodeError, ValueError):
        sys.stderr.write(
            f"no findings object in reviewer output ({envelope.get('terminal_reason')}): {text[-300:]}"
        )
        return 1
    payload["meta"] = {
        "cost_usd": envelope.get("total_cost_usd"),
        "turns": envelope.get("num_turns"),
        "model": next(iter(envelope.get("modelUsage", {})), model),
    }
    print(json.dumps(payload))
    return 0


if __name__ == "__main__":
    sys.exit(main())
