"""A run directory holds everything needed to audit or re-score a benchmark run.

    run.json              what was run: cases, providers, trials, tool version
    findings/<p>.jsonl    every comment each provider made, normalised
    reviews/<p>.jsonl     one row per (case, trial): did it respond, how fast
    verdicts/<j>.jsonl    one file per judge layer, in the order listed in run.json
    adjudication.jsonl    human rulings; these overrule every judge
    calibration.json      each judge's measured accuracy on the probe set
    scores.json           output of `hindsight score`
    report.html           output of `hindsight report`

Nothing is overwritten in place by a later stage: re-judging or re-scoring reads
the raw findings again, so a contested verdict can be changed and the effect on
the leaderboard seen without re-running a single review.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from . import __version__, gitio
from .judge import final_verdicts, load_adjudications, pool_key
from .mirror import Mirror, MirrorError, build_mirror, mirror_diff, verify_mirror
from .model import Case, Finding, Review, Verdict, read_jsonl, write_jsonl
from .reviewers import Reviewer, opaque_id, pull_request, to_findings
from .score import ScoreConfig, control_checks, score_run


class Run:
    def __init__(self, path: Path | str):
        self.path = Path(path)

    # ---- metadata
    @property
    def meta_path(self) -> Path:
        return self.path / "run.json"

    def meta(self) -> dict:
        if self.meta_path.exists():
            return json.loads(self.meta_path.read_text())
        return {
            "tool": f"hindsight {__version__}",
            "created": datetime.now(UTC).isoformat(timespec="seconds"),
            "providers": {},
            "judges": [],
        }

    def save_meta(self, meta: dict) -> None:
        self.path.mkdir(parents=True, exist_ok=True)
        self.meta_path.write_text(json.dumps(meta, indent=2) + "\n")

    # ---- findings and reviews
    def providers(self) -> list[str]:
        return sorted(p.stem for p in (self.path / "reviews").glob("*.jsonl"))

    def findings(self, provider: str | None = None) -> list[Finding]:
        names = [provider] if provider else self.providers()
        return [
            Finding.from_dict(row)
            for name in names
            for row in read_jsonl(self.path / "findings" / f"{name}.jsonl")
        ]

    def reviews(self, provider: str | None = None) -> list[Review]:
        names = [provider] if provider else self.providers()
        return [
            Review.from_dict(row)
            for name in names
            for row in read_jsonl(self.path / "reviews" / f"{name}.jsonl")
        ]

    def write_provider(
        self, provider: str, findings: list[Finding], reviews: list[Review], info: dict
    ) -> None:
        write_jsonl(self.path / "findings" / f"{provider}.jsonl", findings)
        write_jsonl(self.path / "reviews" / f"{provider}.jsonl", reviews)
        meta = self.meta()
        meta["providers"][provider] = info
        self.save_meta(meta)

    # ---- verdicts
    def write_verdicts(self, judge: str, verdicts: list[Verdict]) -> None:
        write_jsonl(self.path / "verdicts" / f"{judge}.jsonl", verdicts)
        meta = self.meta()
        meta["judges"] = [j for j in meta.get("judges", []) if j != judge] + [judge]
        self.save_meta(meta)

    def verdict_layers(self) -> list[list[Verdict]]:
        return [
            [Verdict.from_dict(r) for r in read_jsonl(self.path / "verdicts" / f"{j}.jsonl")]
            for j in self.meta().get("judges", [])
        ]

    @property
    def adjudication_path(self) -> Path:
        return self.path / "adjudication.jsonl"

    def resolved(self) -> dict[str, Verdict]:
        meta = self.meta()
        constructed = {
            name: info["constructed_label"]
            for name, info in meta.get("providers", {}).items()
            if info.get("constructed_label")
        }
        adjudications = (
            load_adjudications(self.adjudication_path) if self.adjudication_path.exists() else []
        )
        return final_verdicts(self.findings(), self.verdict_layers(), adjudications, constructed)

    # ---- scoring
    def score(self, cases: list[Case], cfg: ScoreConfig) -> dict:
        """Everything `scores.json` holds: metrics, control checks, and how the run was judged."""
        meta, findings, reviews = self.meta(), self.findings(), self.reviews()
        final = self.resolved()
        scores = score_run(cases, findings, reviews, final, cfg)
        scores["run"] = meta
        kinds = {name: info.get("kind") for name, info in meta.get("providers", {}).items()}

        # Controls are checked against what the judges said, before any person ruled.
        judged = final_verdicts(findings, self.verdict_layers())
        scores["controls"] = control_checks(cases, findings, judged, scores, meta)

        # What the leaderboard would have said with no human in the loop.
        constructed = {
            n: i["constructed_label"]
            for n, i in meta.get("providers", {}).items()
            if i.get("constructed_label")
        }
        automatic = final_verdicts(findings, self.verdict_layers(), None, constructed)
        auto_scores = score_run(
            cases, findings, reviews, automatic, ScoreConfig(**{**asdict(cfg), "bootstrap_reps": 1})
        )
        rulings: dict[str, dict] = {}
        sources: dict[str, int] = {}
        for f in findings:
            if kinds.get(f.provider) == "control":
                continue
            before, after = automatic[f.id].label, final[f.id].label
            row = rulings.setdefault(
                f.provider,
                dict.fromkeys(
                    ("hits_withdrawn", "hits_added", "valid", "noise", "unruled", "comments"), 0
                ),
            )
            row["comments"] += 1
            row["hits_withdrawn"] += before == "hit" and after != "hit"
            row["hits_added"] += before != "hit" and after == "hit"
            row["valid"] += after == "valid"
            row["noise"] += after == "noise"
            row["unruled"] += after == "unjudged"
            source = final[f.id].source.split(":")[0] or "none"
            sources[source] = sources.get(source, 0) + 1
        for name, row in rulings.items():
            row["catch_automatic"] = auto_scores["providers"][name]["metrics"]["catch_rate"][
                "value"
            ]
            row["catch_final"] = scores["providers"][name]["metrics"]["catch_rate"]["value"]
        scores["rulings"] = rulings
        scores["verdict_sources"] = sources

        # Reviewers that report their own cost (`meta.cost_usd`) get it summed here.
        costs: dict[str, list[float]] = {}
        for r in reviews:
            if r.detail.startswith("{"):
                cost = json.loads(r.detail).get("cost_usd")
                if cost is not None:
                    costs.setdefault(r.provider, []).append(cost)
        for name, values in costs.items():
            if name in scores["providers"]:
                scores["providers"][name]["cost_usd_per_review"] = sum(values) / len(values)
                scores["providers"][name]["cost_usd_total"] = sum(values)

        calibration = self.path / "calibration.json"
        scores["calibration"] = json.loads(calibration.read_text()) if calibration.exists() else {}
        return scores

    # ---- findings that must not be published yet
    def embargoed(self) -> dict[str, str]:
        """finding id -> reason, for every comment an adjudicator has withheld.

        A comment that describes an unfixed security problem in the project
        under review is ruled on like any other, so the scores are right, but
        its text stays out of everything published until the project has been
        told (see docs/DESIGN.md, "Security findings").
        """
        if not self.adjudication_path.exists():
            return {}
        rows = [r for r in load_adjudications(self.adjudication_path) if r.get("embargo")]
        by_pool = {r["pool"]: r["embargo"] for r in rows if r.get("pool")}
        out = {r["finding"]: r["embargo"] for r in rows if r.get("finding")}
        if by_pool:
            for f in self.findings():
                if pool_key(f) in by_pool:
                    out.setdefault(f.id, by_pool[pool_key(f)])
        return out

    def redact(self) -> int:
        """Replace the text of withheld comments, and of the rulings on them, in place.

        Finding ids do not change, so verdicts, rulings and scores still line
        up. The sha256 of the original text is kept, so that when the embargo
        ends the original can be shown to be the text that was ruled on.
        """
        withheld = self.embargoed()
        if not withheld:
            return 0
        changed = 0
        for provider in self.providers():
            path = self.path / "findings" / f"{provider}.jsonl"
            rows = list(read_jsonl(path))
            for row in rows:
                if row["id"] in withheld and not row["body"].startswith("[withheld"):
                    digest = hashlib.sha256(row["body"].encode()).hexdigest()
                    row["body"] = (
                        f"[withheld: {withheld[row['id']]}; sha256 of the original text {digest}]"
                    )
                    changed += 1
            write_jsonl(path, rows)
        # Rulings refer to withheld comments by finding id from now on, and lose their notes.
        findings = {f.id: f for f in self.findings()}
        rows = []
        for row in load_adjudications(self.adjudication_path):
            if row.get("embargo"):
                if row.get("pool"):
                    ids = [
                        fid
                        for fid in withheld
                        if fid in findings and row["embargo"] == withheld[fid]
                    ]
                    for fid in ids:
                        rows.append(
                            {
                                **{k: v for k, v in row.items() if k != "pool"},
                                "finding": fid,
                                "note": "withheld with the comment",
                            }
                        )
                    continue
                row = {**row, "note": "withheld with the comment"}
            rows.append(row)
        write_jsonl(self.adjudication_path, rows)
        return changed


# ------------------------------------------------------------------ upstream


def upstream_name(url: str) -> str:
    return url.rstrip("/").split("/")[-1].removesuffix(".git")


def ensure_upstream(url: str, root: Path) -> Path:
    """Local clone of an upstream repository, cloning it on first use."""
    path = Path(root) / upstream_name(url)
    if not (path / ".git").exists() and not (path / "HEAD").exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "--quiet", url, str(path)], check=True)
    return path


class Mirrors:
    """Builds each case's mirror once per process and hands back a checkout."""

    def __init__(self, upstream_root: Path, work: Path, salt: str = ""):
        self.upstream_root, self.work, self.salt = Path(upstream_root), Path(work), salt
        self._built: dict[str, Mirror] = {}

    def get(self, case: Case) -> Mirror:
        if case.id in self._built:
            return self._built[case.id]
        upstream = ensure_upstream(case.repo, self.upstream_root)
        dest = (self.work / opaque_id(case, self.salt)).resolve()
        stamp = dest / ".git" / "hindsight-mirror.json"
        mirror = None
        if stamp.exists():
            # Reuse a mirror from an earlier invocation, but only after proving
            # again that it is still faithful and still holds nothing extra.
            saved = json.loads(stamp.read_text())
            if (saved.get("base_sha"), saved.get("head_sha")) == (case.base_sha, case.head_sha):
                candidate = Mirror(
                    dest, saved["base_commit"], saved["head_commit"], saved["branch"]
                )
                try:
                    verify_mirror(upstream, case, candidate)
                    mirror = candidate
                except (MirrorError, gitio.GitError):
                    mirror = None
        if mirror is None:
            mirror = build_mirror(upstream, case, dest)
            stamp.write_text(
                json.dumps(
                    {
                        "base_sha": case.base_sha,
                        "head_sha": case.head_sha,
                        "base_commit": mirror.base_commit,
                        "head_commit": mirror.head_commit,
                        "branch": mirror.head_branch,
                    }
                )
            )
        self._built[case.id] = mirror
        return mirror

    def diff(self, case: Case) -> str:
        return mirror_diff(self.get(case))

    def prepare(self, cases: list[Case], jobs: int = 1) -> None:
        """Build or re-verify every mirror, `jobs` at a time.

        Upstream clones are made first, one repository at a time, so that two
        threads never clone the same repository. Each mirror then has its own
        directory, and the work is almost all git subprocesses, so threads
        run in parallel.
        """
        from concurrent.futures import ThreadPoolExecutor

        for url in sorted({c.repo for c in cases}):
            ensure_upstream(url, self.upstream_root)
        with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
            list(pool.map(self.get, list({c.id: c for c in cases}.values())))


# -------------------------------------------------------------- local review


def review_locally(
    run: Run,
    cases: list[Case],
    reviewers: list[Reviewer],
    mirrors: Mirrors,
    trials: int = 1,
    jobs: int = 1,
    log=print,
) -> None:
    """Run each reviewer over each case `trials` times and store what it said.

    Cases run in parallel (each has its own checkout); the trials of one case
    run one after another so that two reviews never share a working tree.
    """
    from concurrent.futures import ThreadPoolExecutor

    mirrors.prepare(cases, jobs)  # build and verify every mirror before any review starts

    for reviewer in reviewers:
        # A deterministic control says the same thing every time; one trial is all it has.
        n_trials = 1 if reviewer.is_control else trials

        def review_case(case: Case, reviewer=reviewer, n_trials=n_trials):
            mirror = mirrors.get(case)
            found_all: list[Finding] = []
            records: list[Review] = []
            for trial in range(n_trials):
                # Leave no trace of one review for the next to find.
                gitio.git(mirror.path, "reset", "--hard", "--quiet", clean=True)
                gitio.git(mirror.path, "clean", "-fdxq", clean=True)
                pr = pull_request(case, mirror, mirrors.salt)
                started = time.monotonic()
                try:
                    comments = reviewer.review(pr, case if reviewer.needs_answer_key else None)
                    meta = getattr(comments, "meta", None)
                    status, detail = "reviewed", json.dumps(meta) if meta else ""
                except Exception as exc:
                    comments, status, detail = [], "error", f"{type(exc).__name__}: {exc}"[:300]
                found = to_findings(reviewer.name, case, trial, comments)
                found_all.extend(found)
                records.append(
                    Review(
                        reviewer.name,
                        case.id,
                        trial,
                        status,
                        len(found),
                        round(time.monotonic() - started, 3),
                        detail,
                    )
                )
            return found_all, records

        with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
            results = list(pool.map(review_case, cases))
        findings = [f for found, _ in results for f in found]
        reviews = [r for _, records in results for r in records]
        info = {
            "kind": "control" if reviewer.is_control else "local",
            "surface": getattr(reviewer, "surface", "local process"),
            "trials": n_trials,
        }
        if reviewer.constructed_label:
            info["constructed_label"] = reviewer.constructed_label
        run.write_provider(reviewer.name, findings, reviews, info)
        failed = sum(r.status != "reviewed" for r in reviews)
        log(
            f"  {reviewer.name:<14} {len(findings):>4} comments on {len(reviews)} reviews"
            + (f" ({failed} failed)" if failed else "")
        )
