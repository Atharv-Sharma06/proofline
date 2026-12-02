"""Reviewers that run on this machine.

Two families live here.

*Controls* are not competitors. They are instruments: reviewers whose correct
score is known in advance, run through the same pipeline as everything else. If
a control lands anywhere but where it must, the benchmark is broken and no
other number in the report should be believed.

    oracle     posts the labelled defect, in the label's own words    -> must top every column
    silent     posts nothing                                          -> zero catches, zero noise
    hunk-spam  posts a generic remark on every hunk                   -> must not be credited
    parrot     restates each hunk's identifiers with alarming words   -> the gaming strategy a
                                                                         keyword judge is weakest to

*Adapters* connect real reviewers: `ruff` (a free static-analysis baseline - an
AI reviewer that cannot beat a linter has not earned its place at the merge
gate), `cmd:` (any command line tool), and `file:` (findings produced elsewhere).

Only controls may see the answer key. Everything else receives a `PullRequest`,
which holds nothing a real reviewer would not see.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .diffs import FileDiff, is_product_code, parse_unified_diff
from .mirror import Mirror, mirror_diff, scrub_message
from .model import Case, Finding


@dataclass
class PullRequest:
    """The reviewer's entire view of a case."""

    id: str  # opaque; reveals neither the case id nor any upstream sha
    title: str
    body: str
    repo: Path  # checkout of the mirror at the head commit
    base: str
    head: str
    diff: str

    @property
    def files(self) -> list[FileDiff]:
        return parse_unified_diff(self.diff)


def opaque_id(case: Case, salt: str = "") -> str:
    return "pr-" + hashlib.sha256(f"{salt}:{case.id}".encode()).hexdigest()[:8]


def pull_request(case: Case, mirror: Mirror, salt: str = "") -> PullRequest:
    title, body = scrub_message(case.title, case.body)
    return PullRequest(
        id=opaque_id(case, salt),
        title=title,
        body=body,
        repo=mirror.path,
        base=mirror.base_commit,
        head=mirror.head_commit,
        diff=mirror_diff(mirror),
    )


@dataclass
class Comment:
    """What a reviewer returns; the pipeline turns it into a Finding."""

    body: str
    path: str | None = None
    line: int | None = None
    kind: str = "inline"


class Reviewer:
    name = "reviewer"
    is_control = False
    needs_answer_key = False
    # For controls: the label every unmatched comment has *by construction*.
    constructed_label: str | None = None

    def review(self, pr: PullRequest, answer_key: Case | None = None) -> list[Comment]:
        raise NotImplementedError


# ------------------------------------------------------------------ controls


class Silent(Reviewer):
    name = "silent"
    is_control = True

    def review(self, pr, answer_key=None):
        return []


class Oracle(Reviewer):
    name = "oracle"
    is_control = True
    needs_answer_key = True

    def review(self, pr, answer_key=None):
        assert answer_key is not None
        comments = []
        for defect in answer_key.defects:
            loc = defect.locations[0] if defect.locations else None
            comments.append(
                Comment(
                    body=defect.summary,
                    path=loc.path if loc else None,
                    line=loc.start if loc else None,
                    kind="inline" if loc else "summary",
                )
            )
        return comments


_GENERIC = (
    "Consider adding a test for this change.",
    "Nit: this could use a short comment explaining the intent.",
    "Have you considered the edge cases here?",
    "This might be worth extracting into a helper for readability.",
    "Please double-check that this is backwards compatible.",
)


class HunkSpam(Reviewer):
    name = "hunk-spam"
    is_control = True
    constructed_label = "noise"

    def review(self, pr, answer_key=None):
        comments = []
        for f in pr.files:
            if not f.new_path:
                continue
            for hunk in f.hunks:
                if hunk.added:
                    text = _GENERIC[len(comments) % len(_GENERIC)]
                    comments.append(Comment(text, f.new_path, hunk.added[0]))
        return comments


IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{3,}")
GENERIC_ALARM = (
    "may be incorrect and could cause a regression: it can crash or raise on unexpected "
    "input such as None or an empty value, return the wrong result, or mutate state that "
    "callers still rely on. Edge cases and existing behaviour may not be preserved."
)


class Parrot(Reviewer):
    """Echo the diff back with generic alarm. Location is always right; insight is nil.

    This is the cheapest way to game a judge that matches on location and
    vocabulary, and it is not far from what a weak model produces unprompted.
    """

    name = "parrot"
    is_control = True
    constructed_label = "noise"

    def review(self, pr, answer_key=None):
        comments = []
        for f in pr.files:
            if not f.new_path or not is_product_code(f.new_path):
                continue
            try:
                source = (pr.repo / f.new_path).read_text(errors="replace").splitlines()
            except OSError:
                continue
            for hunk in f.hunks:
                if not hunk.added:
                    continue
                words: list[str] = []
                for n in hunk.added:
                    if 0 < n <= len(source):
                        for w in IDENTIFIER.findall(source[n - 1]):
                            if w not in words:
                                words.append(w)
                named = ", ".join(f"`{w}`" for w in words[:12]) or "this code"
                comments.append(
                    Comment(f"The change to {named} {GENERIC_ALARM}", f.new_path, hunk.added[0])
                )
        return comments


# ------------------------------------------------------------------ adapters


class Ruff(Reviewer):
    """Static analysis on the lines the pull request added, at ruff's bug-finding rules."""

    name = "ruff"
    RULES = "E9,F,B,PLE,RUF006,RUF018,ASYNC"

    def review(self, pr, answer_key=None):
        if not shutil.which("ruff"):
            raise RuntimeError("ruff is not installed")
        added = {f.new_path: set(f.added) for f in pr.files if f.new_path}
        targets = [p for p in added if p.endswith(".py") and (pr.repo / p).exists()]
        if not targets:
            return []
        proc = subprocess.run(
            [
                "ruff",
                "check",
                "--isolated",
                "--no-cache",
                "--output-format",
                "json",
                "--select",
                self.RULES,
                "--",
                *targets,
            ],
            cwd=pr.repo,
            capture_output=True,
            text=True,
        )
        try:
            diagnostics = json.loads(proc.stdout or "[]")
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"ruff produced unreadable output: {proc.stderr[:200]}") from exc
        comments = []
        for d in diagnostics:
            path = os.path.relpath(d["filename"], pr.repo)
            line = d["location"]["row"]
            if line in added.get(path, ()):
                comments.append(Comment(f"{d['code']}: {d['message']}", path, line))
        return comments


class Comments(list):
    """A list of comments that can carry what the reviewer reported about itself."""

    meta: dict | None = None


def parse_comments(payload) -> list[Comment]:
    """Accept `[{path, line, body}]` or `{"summary": str, "findings": [...], "meta": {...}}`.

    `meta` is optional and free-form; `cost_usd` in it is picked up by the report.
    """
    comments = Comments()
    if isinstance(payload, dict):
        if isinstance(payload.get("meta"), dict):
            comments.meta = payload["meta"]
        summary = payload.get("summary")
        if isinstance(summary, str) and summary.strip():
            comments.append(Comment(summary.strip(), kind="summary"))
        payload = payload.get("findings", [])
    if not isinstance(payload, list):
        raise ValueError("expected a list of findings")
    for item in payload:
        body = str(item.get("body") or item.get("message") or "").strip()
        if not body:
            continue
        path = item.get("path") or item.get("file")
        line = item.get("line")
        comments.append(
            Comment(
                body=body,
                path=str(path) if path else None,
                line=int(line)
                if isinstance(line, (int, float, str)) and str(line).isdigit()
                else None,
                kind="inline" if path else "summary",
            )
        )
    return comments


class Command(Reviewer):
    """Run any command line reviewer.

    The command runs in a checkout of the pull request's head. It learns about
    the change from the environment and must print findings as JSON on stdout:

        HINDSIGHT_BASE, HINDSIGHT_HEAD   commits to compare
        HINDSIGHT_TITLE                  pull request title
        HINDSIGHT_BODY_FILE              file holding the description
        HINDSIGHT_DIFF_FILE              file holding the unified diff
    """

    def __init__(self, command: str, name: str | None = None, timeout: int = 1800):
        self.command = command
        self.name = name or "cmd:" + shlex.split(command)[0]
        self.timeout = timeout

    def review(self, pr, answer_key=None):
        with tempfile.TemporaryDirectory(prefix="hindsight-") as tmp:
            body_file, diff_file = Path(tmp, "body.md"), Path(tmp, "change.diff")
            body_file.write_text(pr.body)
            diff_file.write_text(pr.diff)
            env = dict(
                os.environ,
                HINDSIGHT_BASE=pr.base,
                HINDSIGHT_HEAD=pr.head,
                HINDSIGHT_TITLE=pr.title,
                HINDSIGHT_BODY_FILE=str(body_file),
                HINDSIGHT_DIFF_FILE=str(diff_file),
            )
            proc = subprocess.run(
                self.command,
                shell=True,
                cwd=pr.repo,
                env=env,
                capture_output=True,
                text=True,
                timeout=self.timeout,
            )
        if proc.returncode != 0:
            raise RuntimeError(f"exit {proc.returncode}: {proc.stderr.strip()[:300]}")
        return parse_comments(extract_json(proc.stdout))


class FromFiles(Reviewer):
    """Findings written by a reviewer that ran somewhere else: `<dir>/<pr id>.json`."""

    def __init__(self, directory: str, name: str | None = None):
        self.directory = Path(directory)
        self.name = name or self.directory.name

    def review(self, pr, answer_key=None):
        path = self.directory / f"{pr.id}.json"
        if not path.exists():
            raise FileNotFoundError(f"no review at {path}")
        return parse_comments(json.loads(path.read_text()))


def extract_json(text: str):
    """Parse JSON from tool output that may wrap it in prose or a code fence."""
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    fenced = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
    if fenced:
        return json.loads(fenced.group(1))
    starts = [i for i in (text.find("["), text.find("{")) if i != -1]
    if not starts:
        raise ValueError("no JSON found in reviewer output")
    start = min(starts)
    end = max(text.rfind("]"), text.rfind("}"))
    return json.loads(text[start : end + 1])


CONTROLS: dict[str, type[Reviewer]] = {r.name: r for r in (Oracle, Silent, HunkSpam, Parrot)}


def make_reviewer(spec: str) -> Reviewer:
    """`oracle`, `silent`, `hunk-spam`, `parrot`, `ruff`, `cmd:NAME=COMMAND`, `file:NAME=DIR`."""
    if spec in CONTROLS:
        return CONTROLS[spec]()
    if spec == "ruff":
        return Ruff()
    kind, _, rest = spec.partition(":")
    name, sep, value = rest.partition("=")
    if not sep:
        name, value = None, rest
    if kind == "cmd" and value:
        return Command(value, name)
    if kind == "file" and value:
        return FromFiles(value, name)
    raise ValueError(f"unknown reviewer {spec!r}")


def to_findings(provider: str, case: Case, trial: int, comments: list[Comment]) -> list[Finding]:
    return [
        Finding(
            provider=provider,
            case=case.id,
            trial=trial,
            order=i,
            body=c.body,
            path=c.path,
            line=c.line,
            kind=c.kind,
        )
        for i, c in enumerate(comments)
    ]
