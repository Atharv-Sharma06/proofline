#!/usr/bin/env python3
"""Check that headless reviewer sessions stayed inside their own checkout.

A local agent has a shell. Asking it not to look around is not a control;
reading what it did afterwards is. This scans the transcripts Claude Code keeps
for every session that ran inside a mirror and reports any tool call that

  * touched the benchmark's own files (cases, runs, tools, the upstream clone),
  * used the network, or
  * named a path under the home directory outside its own mirror.

    python tools/audit_cli_sessions.py work/mirrors
"""

import glob
import json
import os
import re
import sys
from collections import Counter

ANSWER_KEY = re.compile(
    r"/cases/|/runs/|/tools/|seed_curation|MINING\.json|pull_requests\.json|/upstream\b"
)
NETWORK = re.compile(
    r"https?://|\bcurl\b|\bwget\b|git\s+(?:fetch|clone|pull|remote|ls-remote)|pip\s+install|\bgh\s"
)
HOME_PATH = re.compile(r'(/home/[^"\s\;|)\']*)')


def main() -> int:
    mirrors = os.path.realpath(sys.argv[1] if len(sys.argv) > 1 else "work/mirrors")
    slug = re.sub(r"[^A-Za-z0-9]", "-", mirrors)
    files = sorted(glob.glob(os.path.expanduser(f"~/.claude/projects/{slug}-*/*.jsonl")))
    tools, flags = Counter(), []
    for path in files:
        root = None
        with open(path, errors="replace") as fh:
            lines = fh.readlines()
        for line in lines:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            cwd = event.get("cwd")
            if cwd and root is None and cwd.startswith(mirrors):
                root = os.path.join(mirrors, os.path.relpath(cwd, mirrors).split(os.sep)[0])
            message = event.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if not isinstance(content, list):
                continue
            for part in content:
                if not (isinstance(part, dict) and part.get("type") == "tool_use"):
                    continue
                tools[part.get("name")] += 1
                blob = json.dumps(part.get("input") or {})
                session = os.path.basename(path)[:8]
                if ANSWER_KEY.search(blob.replace(root or "\0", "")):
                    flags.append(("benchmark files", session, blob[:160]))
                if NETWORK.search(blob):
                    flags.append(("network", session, blob[:160]))
                for found in HOME_PATH.findall(blob):
                    resolved = os.path.normpath(found)
                    # Scratch files under /tmp are fine; other people's files are not.
                    if root and resolved.startswith("/home/") and not resolved.startswith(root):
                        flags.append(("outside its mirror", session, found[:160]))
    print(
        f"{len(files)} sessions, {sum(tools.values())} tool calls: "
        + ", ".join(f"{name} {n}" for name, n in tools.most_common())
    )
    print(f"{len(flags)} call(s) flagged")
    for kind, session, detail in flags[:40]:
        print(f"  {kind:<20} {session}  {detail}")
    return 1 if flags else 0


if __name__ == "__main__":
    sys.exit(main())
