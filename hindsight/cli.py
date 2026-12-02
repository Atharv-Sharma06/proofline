"""Command line entry point. `hindsight --help` lists the stages in pipeline order."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .model import cases_digest, load_cases, read_jsonl, save_case, validate_case, write_jsonl


def _cases(args):
    cases = load_cases(Path(args.cases))
    if getattr(args, "only", None):
        wanted = set(args.only)
        cases = [c for c in cases if c.id in wanted]
    if not cases:
        raise SystemExit(f"no cases found in {args.cases}")
    return cases


def _mirrors(args):
    from .run import Mirrors

    return Mirrors(Path(args.upstream_root), Path(args.work) / "mirrors", args.salt)


# ----------------------------------------------------------------- commands


def cmd_mine(args) -> int:
    from . import mine

    repo = Path(args.repo)
    limits = mine.Limits(max_files=args.max_files, max_code_additions=args.max_additions)
    cases, report = mine.mine_defects(
        repo,
        args.url,
        since=args.since,
        until=args.until,
        limits=limits,
        prefix=args.prefix,
        license=args.license,
        ticket_re=args.ticket_re,
        ticket_url=args.ticket_url,
    )
    controls = []
    if args.controls:
        controls = mine.mine_controls(
            repo,
            args.url,
            match=cases,
            since=args.controls_since or args.since,
            min_age_days=args.min_age_days,
            limits=limits,
            prefix=args.prefix,
            license=args.license,
        )
    out = Path(args.out)
    written = kept = 0
    for case in cases + controls:
        target = out / f"{case.id}.json"
        if target.exists() and not args.force:
            existing = json.loads(target.read_text())
            if existing.get("curation", {}).get("status") == "curated":
                kept += 1
                continue
        save_case(case, out)
        written += 1
    summary = report.to_dict()
    summary["controls"] = [c.id for c in controls]
    if args.rate_window:
        since, until = args.rate_window
        summary["attribution_rate"] = mine.attribution_rate(repo, since, until) | {
            "window": [since, until]
        }
    (out / "MINING.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(f"scanned {report.commits_scanned} commits, found {report.attributions} attributions")
    for reason, n in report.skipped.most_common():
        print(f"  skipped {n:>3}  {reason}")
    print(
        f"wrote {written} case(s) to {out} ({len(cases)} defect, {len(controls)} control"
        + (f"; kept {kept} curated" if kept else "")
        + ")"
    )
    return 0


def cmd_validate(args) -> int:
    cases = _cases(args)
    problems = [p for c in cases for p in validate_case(c, strict=args.strict)]
    for p in problems:
        print(p)
    defects = sum(c.kind == "defect" for c in cases)
    print(
        f"{len(cases)} cases ({defects} defect, {len(cases) - defects} control): "
        + ("ok" if not problems else f"{len(problems)} problem(s)")
    )
    print(f"case set sha256 {cases_digest(cases)}")
    return 1 if problems else 0


def cmd_check_labels(args) -> int:
    """Run each fix's regression test on the change, its parent and the fix."""
    from collections import Counter

    from .run import ensure_upstream
    from .verify import RUNNERS, check_cases, python_for

    cases = [c for c in _cases(args) if c.kind == "defect"]
    upstreams = {
        url: ensure_upstream(url, Path(args.upstream_root))
        for url in sorted({c.repo for c in cases})
    }
    runner = RUNNERS[args.runner]
    print(f"checking {sum(len(c.defects) for c in cases)} label(s) with the {runner.name} runner")
    results = check_cases(
        lambda c: upstreams[c.repo],
        cases,
        runner,
        python_for(args.python),
        jobs=args.jobs,
        extra=tuple(args.runner_arg),
    )
    counts = Counter(r.status for r in results)
    print(", ".join(f"{n} {status}" for status, n in counts.most_common()))
    if args.write:
        by_key = {(r.case, r.defect): r for r in results}
        for case in cases:
            for defect in case.defects:
                if (case.id, defect.id) in by_key:
                    defect.check = by_key[(case.id, defect.id)].to_record(runner.name)
            save_case(case, Path(args.cases))
        print(f"results written to the case files in {args.cases}")
    return 0 if not counts.get("not-reproduced") else 1


def cmd_checkout(args) -> int:
    """Build every mirror and describe each pull request, for reviewers run by hand."""
    from .reviewers import pull_request

    mirrors = _mirrors(args)
    mirrors.prepare(_cases(args), args.jobs)
    manifest = []
    for case in _cases(args):
        pr = pull_request(case, mirrors.get(case), args.salt)
        manifest.append(
            {
                "id": pr.id,
                "title": pr.title,
                "body": pr.body,
                "repo": str(pr.repo),
                "base": pr.base,
                "head": pr.head,
            }
        )
    manifest.sort(key=lambda m: m["id"])  # by opaque id: order tells a reviewer nothing
    out = Path(args.work) / "pull_requests.json"
    out.write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"{len(manifest)} mirror(s) built and verified; manifest at {out}")
    return 0


def cmd_review(args) -> int:
    from .reviewers import make_reviewer
    from .run import Run, review_locally

    run = Run(args.run)
    reviewers = [make_reviewer(spec) for spec in args.reviewer]
    cases = _cases(args)
    print(f"reviewing {len(cases)} case(s) with {len(reviewers)} reviewer(s)")
    review_locally(run, cases, reviewers, _mirrors(args), trials=args.trials, jobs=args.jobs)
    return 0


def cmd_judge(args) -> int:
    from .judge import calibrate, make_judge
    from .run import Run

    run = Run(args.run)
    cases = _cases(args)
    case_map = {c.id: c for c in cases}
    findings = [f for f in run.findings() if f.case in case_map]
    by_case: dict[str, list] = {}
    for f in findings:
        by_case.setdefault(f.case, []).append(f)
    mirrors = _mirrors(args) if any(not s.startswith("lexical") for s in args.judge) else None
    calibration = {}
    for spec in args.judge:
        judge = make_judge(spec)
        diffs = (
            {cid: mirrors.diff(case_map[cid]) for cid in by_case}
            if mirrors and not spec.startswith("lexical")
            else {}
        )
        verdicts = [
            v
            for cid, items in sorted(by_case.items())
            for v in judge.judge(case_map[cid], items, diffs.get(cid, ""))
        ]
        run.write_verdicts(judge.name, verdicts)
        cal = calibrate(judge, cases, diffs)
        calibration[judge.name] = cal
        hits = sum(v.label == "hit" for v in verdicts)
        print(
            f"  {judge.name:<12} {len(verdicts)} comments judged, {hits} hits; "
            f"probes: sensitivity {_pct(cal['sensitivity'])}, specificity {_pct(cal['specificity'])}"
        )
    (run.path / "calibration.json").write_text(json.dumps(calibration, indent=2) + "\n")
    return 0


def _pct(x) -> str:
    return "n/a" if x is None or x != x else f"{100 * x:.0f}%"


def cmd_calibrate(args) -> int:
    from .judge import calibrate, make_judge

    cases = _cases(args)
    for spec in args.judge:
        cal = calibrate(make_judge(spec), cases)
        print(
            f"{cal['judge']}: {cal['probes']} probes  sensitivity {_pct(cal['sensitivity'])}  "
            f"specificity {_pct(cal['specificity'])}  kappa {cal['kappa']:.2f}"
        )
        for kind, row in cal["by_kind"].items():
            print(f"  {kind:<11} {row['correct']}/{row['n']} correct")
        for e in cal["errors"]:
            print(
                f"  WRONG {e['case']}/{e['defect']} [{e['kind']}] expected {e['expect']}: {e['body'][:90]}"
            )
    return 0


def cmd_queue(args) -> int:
    from .judge import adjudication_queue
    from .run import Run

    run = Run(args.run)
    case_map = {c.id: c for c in _cases(args)}
    findings = [f for f in run.findings() if f.case in case_map]
    rows = adjudication_queue(
        case_map,
        findings,
        run.resolved(),
        include=tuple(args.include),
        exclude_providers=tuple(args.exclude_provider),
    )
    if args.with_code:
        # Show the adjudicator the lines the comment points at, as the reviewer saw them.
        mirrors = _mirrors(args)
        for row in rows:
            if not (row["path"] and row["line"]):
                continue
            source = mirrors.get(case_map[row["case"]]).path / row["path"]
            if source.is_file():
                lines = source.read_text(errors="replace").splitlines()
                lo, hi = max(1, row["line"] - 6), min(len(lines), row["line"] + 6)
                row["code"] = "\n".join(
                    f"{n:>5}{'>' if n == row['line'] else ' '} {lines[n - 1]}"
                    for n in range(lo, hi + 1)
                )
    n = write_jsonl(Path(args.out), rows)
    print(f"{n} pooled comment(s) awaiting a ruling -> {args.out}")
    print("fill in label (hit/valid/noise), by, and optionally note, then: hindsight adjudicate")
    return 0


def cmd_adjudicate(args) -> int:
    from .judge import load_adjudications
    from .run import Run

    run = Run(args.run)
    existing = list(read_jsonl(run.adjudication_path))
    seen = {r.get("pool") or r.get("finding") for r in existing}
    added = 0
    for row in read_jsonl(Path(args.source)):
        if not row.get("label"):
            continue
        key = row.get("pool") or row.get("finding")
        if key in seen:
            existing = [r for r in existing if (r.get("pool") or r.get("finding")) != key]
        keep = {
            k: row[k]
            for k in ("pool", "finding", "label", "defect", "by", "note", "embargo")
            if row.get(k)
        }
        existing.append(keep)
        seen.add(key)
        added += 1
    write_jsonl(run.adjudication_path, existing)
    load_adjudications(run.adjudication_path)  # fail loudly on a malformed ruling
    print(f"{added} ruling(s) recorded; {len(existing)} total in {run.adjudication_path}")
    return 0


def cmd_redact(args) -> int:
    from .run import Run

    run = Run(args.run)
    n = run.redact()
    print(
        f"{n} withheld comment(s) redacted in {run.path}; {len(run.embargoed())} under embargo in total"
    )
    return 0


def cmd_score(args) -> int:
    from .run import Run
    from .score import ScoreConfig

    run = Run(args.run)
    cfg = ScoreConfig()
    for name in ("prevalence", "noise_cost_min", "attention_k", "bootstrap_reps", "seed"):
        value = getattr(args, name, None)
        if value is not None:
            setattr(cfg, name, value)
    scores = run.score(_cases(args), cfg)
    (run.path / "scores.json").write_text(
        json.dumps(scores, indent=2, default=_json_default) + "\n"
    )
    _print_table(scores)
    for check in scores["controls"]:
        mark = "ok  " if check["ok"] else "FAIL"
        print(
            f"  control {mark} {check['control']:<10} expected {check['expect']}; {check['observed']}"
        )
    return 0 if all(c["ok"] for c in scores["controls"]) else 2


def _json_default(o):
    if isinstance(o, set):
        return sorted(o)
    raise TypeError(type(o))


def _print_table(scores: dict) -> None:
    k = scores["config"]["attention_k"]
    print(
        f"{'provider':<16}{'catch':>16}{f'catch@{k}':>9}{'noise/PR':>10}"
        f"{'signal':>8}{'clean alarm':>12}{'net min/PR':>12}"
    )
    ranked = sorted(
        scores["providers"].items(),
        key=lambda kv: -_num(kv[1]["metrics"]["net_min_per_pr"]["value"]),
    )
    for name, p in ranked:
        m = p["metrics"]
        c = m["catch_rate"]
        catch = "{} [{}-{}]".format(_pct(c["value"]), _pct(c["lo"]), _pct(c["hi"]))
        print(
            f"{name:<16}{catch:>16}{_pct(m['catch_at_k']['value']):>9}"
            f"{_num(m['noise_per_pr']['value']):>10.2f}{_pct(m['signal_ratio']['value']):>8}"
            f"{_pct(m['control_alarm_rate']['value']):>12}"
            f"{_num(m['net_min_per_pr']['value']):>12.1f}"
        )


def _num(x) -> float:
    return float("nan") if x is None else x


def cmd_report(args) -> int:
    from .report import write_report
    from .run import Run

    run = Run(args.run)
    out = Path(args.out) if args.out else run.path / "report.html"
    write_report(run, _cases(args), out, mining_dir=Path(args.cases), fragment=args.fragment)
    print(f"report written to {out}")
    return 0


def cmd_gh(args) -> int:
    from . import github
    from .run import Run

    run = Run(args.run)
    cfg = github.ReplayConfig.load(Path(args.config))
    if args.action == "plan":
        steps = github.plan(_cases(args), cfg)
        for s in steps:
            print(
                f"{s['provider']:<14} {s['owner']}/{s['repo']}  <- {s['case']} (trial {s['trial']})"
            )
        print(f"{len(steps)} pull request(s) across {len(cfg.providers)} provider(s)")
    elif args.action == "replay":
        github.replay(
            run,
            _cases(args),
            cfg,
            _mirrors(args),
            per_hour=args.per_hour,
            dry_run=args.dry_run,
            limit=args.limit,
        )
    elif args.action == "collect":
        github.collect(run, cfg)
    elif args.action == "archive":
        github.archive(run)
    return 0


# ------------------------------------------------------------------- parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hindsight",
        description="Score code reviewers against regressions that maintainers attributed to a change.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p, run=True, mirrors=False):
        p.add_argument("--cases", default="cases", help="directory of case files")
        p.add_argument("--only", nargs="*", help="restrict to these case ids")
        if run:
            p.add_argument("--run", required=True, help="run directory")
        if mirrors:
            p.add_argument(
                "--upstream-root",
                default="work/upstream",
                help="where upstream clones live (cloned on first use)",
            )
            p.add_argument("--work", default="work", help="scratch directory for mirrors")
            p.add_argument("--salt", default="", help="makes mirror names unguessable")

    p = sub.add_parser("mine", help="derive cases from a repository's history")
    p.add_argument("--repo", required=True, help="local clone to read")
    p.add_argument("--url", required=True, help="canonical clone URL, recorded in each case")
    p.add_argument(
        "--since", required=True, help="only fixes (labels) committed on or after this date"
    )
    p.add_argument("--until")
    p.add_argument("--out", default="cases")
    p.add_argument("--prefix", help="case id prefix (default: repository name)")
    p.add_argument("--license")
    p.add_argument(
        "--ticket-re", help="regex with one group that finds a ticket number in the fix subject"
    )
    p.add_argument("--ticket-url", help="URL template with {n}")
    p.add_argument("--max-files", type=int, default=15)
    p.add_argument("--max-additions", type=int, default=400)
    p.add_argument(
        "--controls", action="store_true", help="also pick one matched control per defect case"
    )
    p.add_argument("--controls-since", help="earliest commit date for controls")
    p.add_argument("--min-age-days", type=int, default=120)
    p.add_argument(
        "--rate-window",
        nargs=2,
        metavar=("SINCE", "UNTIL"),
        help="also measure the share of changes in this window that were later blamed",
    )
    p.add_argument("--force", action="store_true", help="overwrite curated cases too")
    p.set_defaults(fn=cmd_mine)

    p = sub.add_parser("validate", help="check case files")
    common(p, run=False)
    p.add_argument(
        "--strict", action="store_true", help="require a rubric and probes on every defect"
    )
    p.set_defaults(fn=cmd_validate)

    p = sub.add_parser(
        "check-labels", help="run each fix's regression test against the change it blames"
    )
    common(p, run=False)
    p.add_argument("--upstream-root", default="work/upstream")
    p.add_argument("--runner", choices=["django", "pytest"], default="django")
    p.add_argument("--python", help="interpreter with the project's test dependencies installed")
    p.add_argument(
        "--runner-arg",
        action="append",
        default=[],
        help="extra argument for the test runner, e.g. --runner-arg=--settings=test_postgres",
    )
    p.add_argument("--jobs", type=int, default=4)
    p.add_argument("--write", action="store_true", help="record the results in the case files")
    p.set_defaults(fn=cmd_check_labels)

    p = sub.add_parser("checkout", help="build verified mirrors for reviewers run by hand")
    common(p, run=False, mirrors=True)
    p.add_argument("--jobs", type=int, default=4, help="mirrors built in parallel")
    p.set_defaults(fn=cmd_checkout)

    p = sub.add_parser("review", help="run local reviewers and controls")
    common(p, mirrors=True)
    p.add_argument(
        "--reviewer",
        action="append",
        required=True,
        help="oracle | silent | hunk-spam | parrot | ruff | cmd:NAME=COMMAND | file:NAME=DIR",
    )
    p.add_argument("--trials", type=int, default=1)
    p.add_argument("--jobs", type=int, default=1, help="cases reviewed in parallel")
    p.set_defaults(fn=cmd_review)

    p = sub.add_parser("judge", help="label every comment, and measure the judge on the probes")
    common(p, mirrors=True)
    p.add_argument(
        "--judge",
        action="append",
        default=None,
        help="lexical | cmd:NAME=COMMAND (repeat to layer)",
    )
    p.set_defaults(fn=cmd_judge)

    p = sub.add_parser("calibrate", help="measure a judge on the probe set without a run")
    common(p, run=False)
    p.add_argument("--judge", action="append", default=None)
    p.set_defaults(fn=cmd_calibrate)

    p = sub.add_parser("queue", help="export pooled, blinded comments that need a ruling")
    common(p, mirrors=True)
    p.add_argument(
        "--with-code", action="store_true", help="include the code each comment points at"
    )
    p.add_argument("--out", required=True)
    p.add_argument("--include", nargs="*", default=["unjudged"], help="current labels to include")
    p.add_argument("--exclude-provider", nargs="*", default=[])
    p.set_defaults(fn=cmd_queue)

    p = sub.add_parser("adjudicate", help="record rulings from a filled-in queue file")
    p.add_argument("--run", required=True)
    p.add_argument("source", help="queue file with label and by filled in")
    p.set_defaults(fn=cmd_adjudicate)

    p = sub.add_parser(
        "redact", help="replace the text of withheld (embargoed) comments before publishing a run"
    )
    p.add_argument("--run", required=True)
    p.set_defaults(fn=cmd_redact)

    p = sub.add_parser("score", help="compute metrics, intervals and pairwise comparisons")
    common(p)
    p.add_argument("--prevalence", type=float)
    p.add_argument("--noise-cost-min", type=float)
    p.add_argument("--attention-k", type=int)
    p.add_argument("--bootstrap-reps", type=int)
    p.add_argument("--seed", type=int)
    p.set_defaults(fn=cmd_score)

    p = sub.add_parser("report", help="render the HTML report")
    common(p)
    p.add_argument("--out")
    p.add_argument(
        "--fragment",
        action="store_true",
        help="emit page content without the <html> wrapper, for embedding",
    )
    p.set_defaults(fn=cmd_report)

    p = sub.add_parser("gh", help="replay cases as real pull requests on GitHub")
    p.add_argument("action", choices=["plan", "replay", "collect", "archive"])
    common(p, mirrors=True)
    p.add_argument("--config", required=True, help="providers file (see docs/RUNBOOK.md)")
    p.add_argument("--per-hour", type=int, default=30, help="pull requests opened per hour")
    p.add_argument("--limit", type=int, help="open at most this many pull requests now")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_gh)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "judge", "unset") is None:
        args.judge = ["lexical"]
    try:
        return args.fn(args)
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    sys.exit(main())
