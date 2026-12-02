"""Mine benchmark cases from a repository's own history.

Ground truth is not our opinion and not a model's. A change becomes a defect
case only when a later commit, written by the project's maintainers, names it as
the cause of a regression ("Regression in <sha>", a `Fixes: <sha>` trailer, ...).
The label therefore has an author, a date, and a public audit trail.

Three things are derived mechanically from that attribution:

* the pull request to replay: parent(culprit) -> culprit
* where the defect is: the lines the culprit added that the fix had to touch
* when the label became public: the fix's commit date (see docs/DESIGN.md,
  "contamination is about the label, not the code")

Control cases are the other arm of a matched case-control design: changes of
similar size from the same repository that nobody has blamed for anything and
whose added lines still stand untouched.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from . import gitio
from .diffs import (
    diff_stats,
    is_product_code,
    language_of,
    parse_unified_diff,
    to_ranges,
)
from .model import Case, Defect, Evidence, Location

_REC, _FLD = "\x1e", "\x1f"


@dataclass(frozen=True)
class Pattern:
    name: str
    regex: str
    ref: str  # "sha" or "pr"

    def compiled(self) -> re.Pattern[str]:
        return re.compile(self.regex, re.I | re.M)


# High-precision phrasings only: each one is a maintainer stating causation.
# "Refs", "Follow-up to" and "see also" are deliberately absent - they link
# commits without saying one broke the other.
DEFAULT_PATTERNS = (
    Pattern("regression-in-sha", r"\bregression in (?:commit )?([0-9a-f]{7,40})\b", "sha"),
    Pattern("fixes-trailer", r"^fixes:\s*([0-9a-f]{7,40})\b", "sha"),
    Pattern(
        "introduced-in-sha",
        r"\b(?:introduced|caused|broken) (?:in|by) (?:commit )?([0-9a-f]{7,40})\b",
        "sha",
    ),
    Pattern("regression-in-pr", r"\bregression (?:in|from|of) #(\d+)\b", "pr"),
    Pattern("introduced-in-pr", r"\b(?:introduced|caused|broken) (?:in|by) #(\d+)\b", "pr"),
)

_REVERT = re.compile(r"^revert(ed)?\b|this reverts commit", re.I | re.M)
_PR_SUFFIX = re.compile(r"\(#(\d+)\)\s*$")


@dataclass
class Limits:
    """A case must be something a human would be asked to review in one sitting."""

    max_files: int = 15
    max_code_additions: int = 400
    min_code_additions: int = 1


@dataclass
class Attribution:
    fix_sha: str
    fix_date: str
    fix_subject: str
    fix_body: str
    culprit: str  # resolved full sha
    pattern: str
    quote: str


@dataclass
class MiningReport:
    commits_scanned: int = 0
    attributions: int = 0
    skipped: Counter = field(default_factory=Counter)
    emitted: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "commits_scanned": self.commits_scanned,
            "attributions": self.attributions,
            "skipped": dict(self.skipped.most_common()),
            "emitted": self.emitted,
        }


def _log(repo: Path, *args: str) -> list[tuple[str, str, str, str]]:
    """(sha, iso date, subject, body) for each commit selected by `args`."""
    fmt = _FLD.join(["%H", "%cI", "%s", "%b"]) + _REC
    out = gitio.git(repo, "log", f"--format={fmt}", *args)
    rows = []
    for rec in out.split(_REC):
        rec = rec.strip("\n")
        if rec:
            sha, when, subject, body = rec.split(_FLD, 3)
            rows.append((sha, when, subject, body))
    return rows


def pr_index(repo: Path) -> dict[str, str]:
    """Map a pull request number to the commit that squash-merged it."""
    index: dict[str, str] = {}
    for sha, _when, subject, _body in _log(repo, "--no-merges"):
        m = _PR_SUFFIX.search(subject)
        if m:
            index.setdefault(m.group(1), sha)
    return index


def _sentence_around(text: str, start: int, end: int) -> str:
    left = max(text.rfind("\n\n", 0, start), text.rfind(". ", 0, start))
    left = 0 if left == -1 else left + 2
    right_candidates = [i for i in (text.find("\n\n", end), text.find(". ", end)) if i != -1]
    right = min(right_candidates) + 1 if right_candidates else len(text)
    return " ".join(text[left:right].split())


def scan_attributions(
    repo: Path,
    since: str | None = None,
    until: str | None = None,
    patterns: tuple[Pattern, ...] = DEFAULT_PATTERNS,
    report: MiningReport | None = None,
) -> list[Attribution]:
    """Find commits that blame exactly one earlier commit for a regression."""
    report = report if report is not None else MiningReport()
    args = ["--no-merges"]
    if since:
        args.append(f"--since={since}")
    if until:
        args.append(f"--until={until}")
    rows = _log(repo, *args)
    report.commits_scanned += len(rows)
    compiled = [(p, p.compiled()) for p in patterns]
    prs: dict[str, str] | None = None
    found: list[Attribution] = []
    for sha, when, subject, body in rows:
        text = f"{subject}\n\n{body}"
        culprits: dict[str, tuple[str, str]] = {}
        for pattern, rx in compiled:
            for m in rx.finditer(text):
                ref = m.group(1)
                if pattern.ref == "pr":
                    if prs is None:
                        prs = pr_index(repo)
                    resolved = prs.get(ref)
                else:
                    resolved = gitio.rev_parse(repo, ref)
                if resolved is None:
                    report.skipped["unresolvable-reference"] += 1
                    continue
                culprits.setdefault(
                    resolved, (pattern.name, _sentence_around(text, m.start(), m.end()))
                )
        if not culprits:
            continue
        if len(culprits) > 1:
            # Shared blame cannot be replayed as one pull request.
            report.skipped["blames-several-commits"] += 1
            continue
        ((culprit, (name, quote)),) = culprits.items()
        found.append(Attribution(sha, when, subject, body, culprit, name, quote))
    report.attributions += len(found)
    return found


# ------------------------------------------------------------- localisation


def _blame(repo: Path, rev: str, path: str, start: int, end: int) -> list[tuple[str, str, int]]:
    """(commit, path in that commit, line in that commit) for lines start..end at rev."""
    out = gitio.git(
        repo, "blame", "--line-porcelain", "-L", f"{start},{end}", rev, "--", path, check=False
    )
    result: list[tuple[str, str, int]] = []
    sha, orig_line, filename = "", 0, path
    for line in out.splitlines():
        if line.startswith("\t"):
            result.append((sha, filename, orig_line))
        elif re.match(r"^[0-9a-f]{40} \d+ \d+", line):
            parts = line.split()
            sha, orig_line = parts[0], int(parts[1])
        elif line.startswith("filename "):
            filename = line[len("filename ") :]
    return result


def localize(repo: Path, culprit: str, fix: str) -> tuple[str, list[Location]]:
    """Where in the culprit's diff the defect lives, and how we know.

    Returns (anchor, locations) with line numbers in the culprit's own version
    of each file, which is the head of the replayed pull request.
    """
    fix_parent = f"{fix}^"
    fix_files = [
        f
        for f in parse_unified_diff(gitio.unified_diff(repo, fix_parent, fix))
        if f.old_path and is_product_code(f.old_path)
    ]

    def collect(ranges_of) -> dict[str, list[int]]:
        lines: dict[str, list[int]] = {}
        for f in fix_files:
            for start, end in ranges_of(f):
                for sha, path, line in _blame(repo, fix_parent, f.old_path, start, end):
                    if sha == culprit:
                        lines.setdefault(path, []).append(line)
        return lines

    def as_locations(lines: dict[str, list[int]]) -> list[Location]:
        return [
            Location(path, a, b) for path in sorted(lines) for a, b in to_ranges(lines[path], gap=2)
        ]

    # 1. Lines the culprit wrote that the fix deleted or rewrote.
    culprit_lines = collect(lambda f: to_ranges(f.removed))
    if culprit_lines:
        return "culprit-lines", as_locations(culprit_lines)

    # 2. The fix only inserted code: use culprit-written lines around the insertions.
    context = collect(
        lambda f: [(h.old_start, h.old_start + h.old_count - 1) for h in f.hunks if h.old_count]
    )
    if context:
        return "insertion-context", as_locations(context)

    # 3. Same file, different lines.
    culprit_files = {
        f.path: f for f in parse_unified_diff(gitio.unified_diff(repo, f"{culprit}^", culprit))
    }
    shared: dict[str, list[int]] = {}
    for f in fix_files:
        hit = culprit_files.get(f.old_path)
        if hit and hit.added:
            shared[hit.path] = hit.added
    if shared:
        return "shared-file", as_locations(shared)

    # 4. The fix is somewhere the culprit never went: the bug is an omission.
    return "omission", []


# ------------------------------------------------------------- case building


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _reviewable(repo: Path, sha: str, limits: Limits) -> tuple[str | None, dict[str, int], list]:
    """(reason to skip or None, stats, parsed diff) for a candidate change."""
    parents = gitio.parents(repo, sha)
    if len(parents) != 1:
        return "merge-or-root-commit", {}, []
    files = parse_unified_diff(gitio.unified_diff(repo, parents[0], sha))
    stats = diff_stats(files)
    if stats["code_files"] == 0:
        return "no-product-code", stats, files
    if stats["files"] > limits.max_files:
        return "too-many-files", stats, files
    if stats["code_additions"] > limits.max_code_additions:
        return "too-large", stats, files
    if stats["code_additions"] < limits.min_code_additions:
        return "too-small", stats, files
    return None, stats, files


def _dominant_language(files: list) -> str:
    counts: Counter = Counter()
    for f in files:
        lang = language_of(f.path)
        if lang and is_product_code(f.path):
            counts[lang] += len(f.added) + 1
    return counts.most_common(1)[0][0] if counts else "unknown"


def build_defect_case(
    repo: Path,
    url: str,
    attr: Attribution,
    limits: Limits,
    *,
    prefix: str,
    license: str | None = None,
    ticket_re: str | None = None,
    ticket_url: str | None = None,
) -> tuple[Case | None, str | None]:
    """Turn one attribution into a case, or explain why it is not usable."""
    if _REVERT.search(f"{attr.fix_subject}\n{attr.fix_body}"):
        # A revert withdraws the whole change; it does not point at a defect.
        return None, "fix-is-a-revert"
    reason, stats, files = _reviewable(repo, attr.culprit, limits)
    if reason:
        return None, f"culprit-{reason}"
    fix_files = parse_unified_diff(gitio.unified_diff(repo, f"{attr.fix_sha}^", attr.fix_sha))
    if not any(is_product_code(f.path) for f in fix_files):
        return None, "fix-touches-no-product-code"

    anchor, locations = localize(repo, attr.culprit, attr.fix_sha)
    subject, body = gitio.commit_message(repo, attr.culprit)
    head_date = gitio.commit_date(repo, attr.culprit)
    days = (datetime.fromisoformat(attr.fix_date) - datetime.fromisoformat(head_date)).days

    ticket = None
    if ticket_re and ticket_url:
        m = re.search(ticket_re, attr.fix_subject)
        if m:
            ticket = ticket_url.format(n=m.group(1))

    case = Case(
        id=f"{prefix}-{attr.culprit[:8]}",
        kind="defect",
        repo=url,
        base_sha=gitio.parents(repo, attr.culprit)[0],
        head_sha=attr.culprit,
        title=subject,
        body=body,
        language=_dominant_language(files),
        head_date=head_date[:10],
        stats=stats,
        license=license,
        evidence=Evidence(
            fix_sha=attr.fix_sha,
            fix_subject=attr.fix_subject,
            fix_date=attr.fix_date[:10],
            quote=attr.quote,
            pattern=attr.pattern,
            ticket=ticket,
            days_to_fix=days,
        ),
        defects=[
            Defect(
                id="d1",
                # Placeholders until a curator reads the fix: the miner knows that
                # there is a defect and where, not what it is or how bad.
                summary=attr.fix_subject,
                severity="medium",
                category="uncurated",
                locations=locations,
                anchor=anchor,
            )
        ],
        curation={"status": "auto"},
    )
    return case, None


def mine_defects(
    repo: Path,
    url: str,
    *,
    since: str,
    until: str | None = None,
    limits: Limits | None = None,
    prefix: str | None = None,
    license: str | None = None,
    ticket_re: str | None = None,
    ticket_url: str | None = None,
    patterns: tuple[Pattern, ...] = DEFAULT_PATTERNS,
) -> tuple[list[Case], MiningReport]:
    """Mine defect cases whose *fix* (the label) landed in [since, until]."""
    limits = limits or Limits()
    prefix = prefix or _slug(url.rstrip("/").split("/")[-1].removesuffix(".git"))
    report = MiningReport()
    cases: dict[str, Case] = {}
    for attr in scan_attributions(repo, since, until, patterns, report):
        case, reason = build_defect_case(
            repo,
            url,
            attr,
            limits,
            prefix=prefix,
            license=license,
            ticket_re=ticket_re,
            ticket_url=ticket_url,
        )
        if case is None:
            report.skipped[reason] += 1
            continue
        if case.id in cases:
            # One change blamed by two fixes holds two defects.
            extra = case.defects[0]
            extra.id = f"d{len(cases[case.id].defects) + 1}"
            cases[case.id].defects.append(extra)
            cases[case.id].curation.setdefault("also_fixed_by", []).append(attr.fix_sha)
            continue
        cases[case.id] = case
    report.emitted = sorted(cases)
    return [cases[k] for k in sorted(cases)], report


# ------------------------------------------------------------------ controls


def blamed_commits(repo: Path, patterns: tuple[Pattern, ...] = DEFAULT_PATTERNS) -> set[str]:
    """Every commit that anything in history blames, reverts, or names as a culprit."""
    blamed = {a.culprit for a in scan_attributions(repo, patterns=patterns)}
    by_subject: dict[str, str] = {}
    rows = _log(repo, "--no-merges")
    for sha, _when, subject, _body in rows:
        by_subject.setdefault(subject, sha)
    for _sha, _when, subject, body in rows:
        for m in re.finditer(r"this reverts commit ([0-9a-f]{7,40})", body, re.I):
            resolved = gitio.rev_parse(repo, m.group(1))
            if resolved:
                blamed.add(resolved)
        m = re.match(r'^Revert(?:ed)? "(.+)"\.?$', subject)
        if m and m.group(1) in by_subject:
            blamed.add(by_subject[m.group(1)])
    return blamed


def survival(repo: Path, sha: str, files: list, at: str = "HEAD") -> float:
    """Share of the product-code lines `sha` added that are still its lines at `at`."""
    added = alive = 0
    listing = gitio.tree_listing(repo, at)
    for f in files:
        if not is_product_code(f.path) or not f.added:
            continue
        added += len(f.added)
        if f.path not in listing:
            continue
        out = gitio.git(repo, "blame", "--porcelain", at, "--", f.path, check=False)
        alive += sum(
            int(parts[3])
            for parts in (ln.split() for ln in out.splitlines() if ln.startswith(sha))
            if len(parts) == 4
        )
    return alive / added if added else 0.0


def mine_controls(
    repo: Path,
    url: str,
    *,
    match: list[Case],
    since: str,
    min_age_days: int = 120,
    min_survival: float = 0.95,
    limits: Limits | None = None,
    prefix: str | None = None,
    license: str | None = None,
    seed: str = "hindsight",
    today: date | None = None,
) -> list[Case]:
    """Pick one unblamed, surviving change per defect case, matched on size.

    A control is not proof of a clean change - no such proof exists. It is a
    change that has been in the tree for `min_age_days` without anyone blaming,
    reverting or rewriting it. Comments on controls are therefore not assumed
    to be noise: they go to adjudication like any other unmatched comment.
    """
    limits = limits or Limits()
    prefix = prefix or _slug(url.rstrip("/").split("/")[-1].removesuffix(".git"))
    head_day = datetime.fromisoformat(gitio.commit_date(repo, "HEAD")).date()
    cutoff = (today or head_day) - timedelta(days=min_age_days)
    excluded = blamed_commits(repo) | {c.head_sha for c in match}

    candidates = [
        row
        for row in _log(repo, "--no-merges", f"--since={since}", f"--until={cutoff}")
        if row[0] not in excluded
    ]
    # A seeded hash gives an arbitrary but reproducible order to draw from.
    candidates.sort(key=lambda r: hashlib.sha256(f"{seed}:{r[0]}".encode()).hexdigest())

    pool: list[tuple[str, str, dict[str, int], list]] = []
    for sha, when, _subject, _body in candidates:
        if len(pool) >= 6 * max(len(match), 1):
            break
        reason, stats, files = _reviewable(repo, sha, limits)
        if reason or stats["code_additions"] < 3:
            continue
        pool.append((sha, when, stats, files))

    controls: list[Case] = []
    used: set[str] = set()
    for target in sorted(match, key=lambda c: c.id):
        want = target.stats.get("code_additions", 0)
        ranked = sorted(
            (p for p in pool if p[0] not in used),
            key=lambda p: abs(p[2]["code_additions"] - want),
        )
        for sha, when, stats, files in ranked:
            used.add(sha)
            if survival(repo, sha, files) < min_survival:
                continue
            subject, body = gitio.commit_message(repo, sha)
            controls.append(
                Case(
                    id=f"{prefix}-{sha[:8]}",
                    kind="control",
                    repo=url,
                    base_sha=gitio.parents(repo, sha)[0],
                    head_sha=sha,
                    title=subject,
                    body=body,
                    language=_dominant_language(files),
                    head_date=when[:10],
                    stats=stats,
                    license=license,
                    curation={
                        "status": "auto",
                        "matched_to": target.id,
                        "survival_checked_at": gitio.rev_parse(repo, "HEAD"),
                    },
                )
            )
            break
    return controls


def attribution_rate(repo: Path, since: str, until: str) -> dict[str, float | int]:
    """Share of product-code changes in a window that were later blamed.

    This is a floor on how often a merged change carries a regression in this
    repository: only bugs that were found, fixed, and explicitly attributed are
    counted. The scorer uses a prevalence assumption to weigh noise on clean
    changes against catches on defective ones; this number grounds it.
    """
    blamed = blamed_commits(repo)
    total = hits = 0
    for sha, *_ in _log(repo, "--no-merges", f"--since={since}", f"--until={until}"):
        parents = gitio.parents(repo, sha)
        if len(parents) != 1:
            continue
        names = gitio.git(repo, "diff", "--name-only", parents[0], sha).splitlines()
        if not any(is_product_code(n) for n in names):
            continue
        total += 1
        hits += sha in blamed
    return {"changes": total, "blamed": hits, "rate": hits / total if total else 0.0}
