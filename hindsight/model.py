"""Data model: cases, defects, findings, verdicts.

Everything is plain JSON on disk. Dataclasses here are the single source of truth
for the shape of those files; `validate_case` is what `hindsight validate` runs.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

SEVERITIES = ("critical", "high", "medium", "low")
CASE_KINDS = ("defect", "control")

# How a defect location was derived. Ordered from strongest to weakest evidence.
ANCHORS = (
    "culprit-lines",  # lines the PR added that the later fix had to change or delete
    "insertion-context",  # PR-added lines next to where the fix had to insert code
    "shared-file",  # PR hunks in a file the fix also touched
    "omission",  # the PR is wrong for what it left out; no line carries the bug
    "curated",  # set by hand
)

# Outcome of running a fix's regression test against the change (see verify.py).
CHECK_STATUSES = (
    "confirmed",  # fails on the change, passes on its parent and on the fix
    "different-failure",  # fails on the parent too, with another error: compare the change's failure with the label
    "fails-before",  # fails on the parent with the same error: the test cannot isolate this change
    "not-reproduced",  # passes on the change: the label or the attribution is in doubt
    "cannot-run",  # the fix's tests cannot be loaded on the change's tree
    "skipped",  # every test skipped here, e.g. it needs another database
    "no-test",  # the fix added or changed no test
    "broken",  # the tests do not pass even on the fix in this environment
)

# Final label for one review comment.
LABELS = (
    "hit",  # identifies a labelled defect
    "valid",  # a real, actionable issue that is not in the labels (adjudicated)
    "noise",  # wrong, unactionable, or not worth a reader's time (adjudicated)
    "unjudged",  # nobody has ruled on it yet
)


class SchemaError(ValueError):
    pass


def _from(cls, data: dict[str, Any]):
    names = {f.name for f in fields(cls)}
    unknown = set(data) - names
    if unknown:
        raise SchemaError(f"{cls.__name__}: unknown field(s) {sorted(unknown)}")
    return cls(**data)


@dataclass
class Location:
    path: str
    start: int
    end: int

    def contains(self, path: str | None, line: int | None, tolerance: int = 0) -> bool:
        if path != self.path or line is None:
            return False
        return self.start - tolerance <= line <= self.end + tolerance


@dataclass
class Rubric:
    """What a comment has to say to count as identifying the defect.

    `must` is a list of concept groups. Each group is a list of alternative
    case-insensitive regular expressions; a group is satisfied when any one
    alternative matches the comment. `min_groups` groups must be satisfied
    (default: all of them).
    """

    must: list[list[str]] = field(default_factory=list)
    min_groups: int | None = None

    def required(self) -> int:
        return len(self.must) if self.min_groups is None else self.min_groups


@dataclass
class Probe:
    """A hand-written comment with a known correct verdict, used to measure a judge."""

    body: str
    expect: str  # "hit" | "miss"
    path: str | None = None
    line: int | None = None
    why: str = ""


@dataclass
class Defect:
    id: str
    summary: str
    severity: str
    category: str
    locations: list[Location] = field(default_factory=list)
    anchor: str = "curated"
    rubric: Rubric = field(default_factory=Rubric)
    probes: list[Probe] = field(default_factory=list)
    fix_sha: str | None = None  # the commit that fixed this defect; default: evidence.fix_sha
    check: dict[str, Any] | None = None  # result of `hindsight check-labels`

    @staticmethod
    def from_dict(d: dict[str, Any]) -> Defect:
        d = dict(d)
        d["locations"] = [_from(Location, x) for x in d.get("locations", [])]
        d["rubric"] = _from(Rubric, d.get("rubric", {}))
        d["probes"] = [_from(Probe, x) for x in d.get("probes", [])]
        return _from(Defect, d)


@dataclass
class Evidence:
    """Why we believe the change is defective. All of it is checkable upstream."""

    fix_sha: str
    fix_subject: str
    fix_date: str  # ISO date; this is the date the *label* became public
    quote: str  # the sentence in the fix message that names the offending change
    pattern: str  # which attribution pattern matched
    ticket: str | None = None
    days_to_fix: int | None = None


@dataclass
class Case:
    id: str
    kind: str  # "defect" | "control"
    repo: str  # upstream clone URL
    base_sha: str
    head_sha: str
    title: str
    body: str
    language: str
    head_date: str
    stats: dict[str, int] = field(default_factory=dict)
    evidence: Evidence | None = None
    defects: list[Defect] = field(default_factory=list)
    license: str | None = None
    curation: dict[str, Any] = field(default_factory=dict)
    schema: int = SCHEMA_VERSION

    @staticmethod
    def from_dict(d: dict[str, Any]) -> Case:
        d = dict(d)
        ev = d.get("evidence")
        d["evidence"] = _from(Evidence, ev) if ev else None
        d["defects"] = [Defect.from_dict(x) for x in d.get("defects", [])]
        return _from(Case, d)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def label_date(self) -> str | None:
        """Date after which the label could be in a model's training data."""
        return self.evidence.fix_date if self.evidence else None


@dataclass
class Finding:
    """One review comment, normalised across providers."""

    provider: str
    case: str
    trial: int
    order: int  # position in the order a reader meets the comments
    body: str
    path: str | None = None
    line: int | None = None  # line in the head (post-change) version of the file
    kind: str = "inline"  # "inline" | "summary"
    created_at: str | None = None
    id: str = ""

    def __post_init__(self) -> None:
        if not self.id:
            self.id = finding_id(self)

    @staticmethod
    def from_dict(d: dict[str, Any]) -> Finding:
        return _from(Finding, d)


def finding_id(f: Finding) -> str:
    key = json.dumps(
        [f.provider, f.case, f.trial, f.order, f.path, f.line, f.body], ensure_ascii=False
    )
    return hashlib.sha256(key.encode()).hexdigest()[:12]


@dataclass
class Review:
    """What happened when one provider was asked to review one case once."""

    provider: str
    case: str
    trial: int
    status: str  # "reviewed" | "no_response" | "error"
    n_findings: int = 0
    latency_s: float | None = None
    detail: str = ""

    @staticmethod
    def from_dict(d: dict[str, Any]) -> Review:
        return _from(Review, d)


@dataclass
class Verdict:
    finding: str
    label: str
    defect: str | None = None
    source: str = ""  # which judge or adjudicator produced it
    reason: str = ""

    @staticmethod
    def from_dict(d: dict[str, Any]) -> Verdict:
        return _from(Verdict, d)


# ---------------------------------------------------------------- file helpers


def load_case(path: Path) -> Case:
    return Case.from_dict(json.loads(Path(path).read_text()))


def load_cases(directory: Path) -> list[Case]:
    # Files with an upper-case name (MINING.json) are metadata, not cases.
    paths = [p for p in sorted(Path(directory).glob("*.json")) if not p.stem.isupper()]
    cases = [load_case(p) for p in paths]
    seen: set[str] = set()
    for c in cases:
        if c.id in seen:
            raise SchemaError(f"duplicate case id {c.id}")
        seen.add(c.id)
    return cases


def cases_digest(cases: Iterable[Case]) -> str:
    """sha256 over the full content of a case set: labels, rubrics, probes, curation.

    Publish it before running anyone's reviewer. Any later change to any case,
    including a corrected label, gives a different digest, so a reader can tell
    whether the cases that were scored are the cases that were announced.
    Formatting of the files on disk does not affect it.
    """
    canonical = json.dumps(
        [c.to_dict() for c in sorted(cases, key=lambda c: c.id)],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def save_case(case: Case, directory: Path) -> Path:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{case.id}.json"
    path.write_text(json.dumps(case.to_dict(), indent=2, ensure_ascii=False) + "\n")
    return path


def read_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    path = Path(path)
    if not path.exists():
        return
    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if line:
                yield json.loads(line)


def write_jsonl(path: Path, rows: Iterable[Any]) -> int:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with path.open("w") as fh:
        for row in rows:
            if not isinstance(row, dict):
                row = asdict(row)
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            n += 1
    return n


# ------------------------------------------------------------------ validation

_SHA = re.compile(r"^[0-9a-f]{40}$")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}")


def validate_case(case: Case, *, strict: bool = False) -> list[str]:
    """Return a list of problems. Empty list means the case is usable.

    `strict` additionally requires what a case needs before it may count toward
    a published score: a curated rubric and judge probes on every defect.
    """
    problems: list[str] = []

    def bad(msg: str) -> None:
        problems.append(f"{case.id}: {msg}")

    if case.kind not in CASE_KINDS:
        bad(f"kind must be one of {CASE_KINDS}")
    for name in ("base_sha", "head_sha"):
        if not _SHA.match(getattr(case, name)):
            bad(f"{name} must be a full 40-character sha")
    if not case.title.strip():
        bad("title is empty")
    if not _ISO_DATE.match(case.head_date):
        bad("head_date must be an ISO date")

    if case.kind == "control":
        if case.defects:
            bad("a control case must not list defects")
        if case.evidence:
            bad("a control case must not carry fix evidence")
        return problems

    if not case.evidence:
        bad("a defect case needs evidence (the fix that names this change)")
    else:
        if not _SHA.match(case.evidence.fix_sha):
            bad("evidence.fix_sha must be a full sha")
        if not _ISO_DATE.match(case.evidence.fix_date):
            bad("evidence.fix_date must be an ISO date")
        if not case.evidence.quote.strip():
            bad("evidence.quote is empty: keep the sentence that attributes the bug")
    if not case.defects:
        bad("a defect case needs at least one defect")

    ids = [d.id for d in case.defects]
    if len(set(ids)) != len(ids):
        bad("defect ids must be unique within the case")

    for d in case.defects:
        where = f"defect {d.id}"
        if d.severity not in SEVERITIES:
            bad(f"{where}: severity must be one of {SEVERITIES}")
        if d.anchor not in ANCHORS:
            bad(f"{where}: anchor must be one of {ANCHORS}")
        if not d.summary.strip():
            bad(f"{where}: summary is empty")
        if not d.locations and d.anchor != "omission":
            bad(f"{where}: no locations (use anchor 'omission' if no line carries the bug)")
        for loc in d.locations:
            if loc.start < 1 or loc.end < loc.start:
                bad(f"{where}: bad line range {loc.start}-{loc.end} in {loc.path}")
        for group in d.rubric.must:
            if not group:
                bad(f"{where}: empty rubric group")
            for alt in group:
                try:
                    re.compile(alt, re.I)
                except re.error as exc:
                    bad(f"{where}: rubric pattern {alt!r} does not compile: {exc}")
        if d.rubric.must and not (1 <= d.rubric.required() <= len(d.rubric.must)):
            bad(f"{where}: rubric.min_groups out of range")
        for p in d.probes:
            if p.expect not in ("hit", "miss"):
                bad(f"{where}: probe.expect must be 'hit' or 'miss'")
        if d.fix_sha is not None and not _SHA.match(d.fix_sha):
            bad(f"{where}: fix_sha must be a full sha")
        if d.check is not None and d.check.get("status") not in CHECK_STATUSES:
            bad(f"{where}: check.status must be one of {CHECK_STATUSES}")
        if strict:
            if not d.rubric.must:
                bad(f"{where}: no rubric (strict)")
            expects = {p.expect for p in d.probes}
            if expects != {"hit", "miss"}:
                bad(f"{where}: needs at least one 'hit' probe and one 'miss' probe (strict)")
    return problems
