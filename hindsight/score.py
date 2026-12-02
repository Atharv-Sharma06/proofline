"""Turn verdicts into numbers a buyer can act on.

The scoring rules encode four positions (argued in docs/DESIGN.md):

1. Recall alone rewards the reviewer that says the most. Every catch rate here
   is reported next to what it cost the reader to get it.
2. Attention is finite. `catch@k` asks what a developer who reads only the
   first k comments on each pull request would have learned.
3. Most real pull requests are fine. A benchmark made only of defective changes
   hides the price of noise, so quantities a team would feel in production are
   re-weighted to a stated defect prevalence using the control cases.
4. Small benchmarks cannot rank close competitors. Everything carries a
   bootstrap interval over cases, and pairs of providers get a paired test.
"""

from __future__ import annotations

import random
import statistics
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field

from . import stats
from .model import Case, Finding, Review, Verdict, cases_digest

SEVERITY_ORDER = ("critical", "high", "medium", "low")


@dataclass
class ScoreConfig:
    # Relative importance of catching a defect, by severity.
    severity_weight: dict[str, float] = field(
        default_factory=lambda: {"critical": 8.0, "high": 4.0, "medium": 2.0, "low": 1.0}
    )
    # Minutes an escaped defect costs (triage, fix, release, users). Assumptions,
    # not measurements: the report shows how the ranking moves when they change.
    escape_cost_min: dict[str, float] = field(
        default_factory=lambda: {"critical": 2400.0, "high": 480.0, "medium": 120.0, "low": 30.0}
    )
    noise_cost_min: float = 5.0  # read, investigate, dismiss
    valid_value_min: float = 10.0  # a real issue outside the labels, raised before merge
    prevalence: float = 0.10  # share of real pull requests that carry a labelled-grade defect
    attention_k: int = 3
    bootstrap_reps: int = 2000
    seed: int = 20261201


@dataclass
class Unit:
    """One provider reviewing one case once."""

    reviewed: bool
    latency_s: float | None
    comments: int = 0
    hits: int = 0
    valid: int = 0
    noise: int = 0
    unjudged: int = 0
    caught: set = field(default_factory=set)
    caught_at_k: set = field(default_factory=set)


def counts_as_comment(f: Finding, label: str) -> bool:
    """An unjudged general comment is treated as framing, not as a finding.

    Most reviewers open with a walkthrough of the change. Counting that as noise
    would punish a courtesy; counting it as signal would reward padding. It
    counts once a judge has ruled on it, and it can always earn a catch.
    """
    return f.kind == "inline" or label != "unjudged"


def build_units(
    cases: dict[str, Case],
    findings: list[Finding],
    reviews: list[Review],
    verdicts: dict[str, Verdict],
    k: int,
) -> dict[str, dict[str, dict[int, Unit]]]:
    """provider -> case -> trial -> Unit."""
    units: dict[str, dict[str, dict[int, Unit]]] = defaultdict(lambda: defaultdict(dict))
    for r in reviews:
        if r.case in cases:
            units[r.provider][r.case][r.trial] = Unit(r.status == "reviewed", r.latency_s)
    grouped: dict[tuple[str, str, int], list[Finding]] = defaultdict(list)
    for f in findings:
        grouped[(f.provider, f.case, f.trial)].append(f)
    for (provider, case_id, trial), items in grouped.items():
        if case_id not in cases:
            continue
        unit = units[provider][case_id].setdefault(trial, Unit(True, None))
        read = 0
        for f in sorted(items, key=lambda f: f.order):
            v = verdicts[f.id]
            if not counts_as_comment(f, v.label):
                continue
            read += 1
            unit.comments += 1
            if v.label == "hit":
                unit.hits += 1
                unit.caught.add(v.defect)
                if read <= k:
                    unit.caught_at_k.add(v.defect)
            elif v.label == "valid":
                unit.valid += 1
            elif v.label == "noise":
                unit.noise += 1
            else:
                unit.unjudged += 1
    return units


@dataclass
class CaseStat:
    """Per-case sufficient statistics for one provider, averaged over trials."""

    kind: str
    weight: float = 0.0  # total severity weight of the case's defects
    caught_w: float = 0.0  # severity weight caught
    caught_w_at_k: float = 0.0
    defects: int = 0
    caught_n: float = 0.0
    caught_by_sev: dict = field(default_factory=dict)  # severity -> mean count caught
    comments: float = 0.0
    signal: float = 0.0  # hit + valid
    valid: float = 0.0
    noise: float = 0.0
    unjudged: float = 0.0
    alarm: float = 0.0  # share of trials with a comment not ruled valid
    reviewed: float = 0.0
    catch_score: float = 0.0  # caught_w / weight, for paired tests


def case_stats(case: Case, trials: dict[int, Unit], cfg: ScoreConfig) -> CaseStat:
    s = CaseStat(kind=case.kind)
    n = max(len(trials), 1)
    s.defects = len(case.defects)
    s.weight = sum(cfg.severity_weight[d.severity] for d in case.defects)
    by_sev: dict[str, float] = defaultdict(float)
    for u in trials.values():
        s.reviewed += u.reviewed / n
        s.comments += u.comments / n
        s.signal += (u.hits + u.valid) / n
        s.valid += u.valid / n
        s.noise += u.noise / n
        s.unjudged += u.unjudged / n
        s.alarm += (u.noise + u.unjudged > 0) / n
        for d in case.defects:
            if d.id in u.caught:
                s.caught_w += cfg.severity_weight[d.severity] / n
                s.caught_n += 1 / n
                by_sev[d.severity] += 1 / n
            if d.id in u.caught_at_k:
                s.caught_w_at_k += cfg.severity_weight[d.severity] / n
    s.caught_by_sev = dict(by_sev)
    s.catch_score = s.caught_w / s.weight if s.weight else 0.0
    return s


def _ratio(num: float, den: float) -> float:
    return num / den if den else float("nan")


def aggregate(
    defect: list[CaseStat], control: list[CaseStat], cfg: ScoreConfig
) -> dict[str, float]:
    """All headline metrics from lists of per-case statistics."""
    nd, nc = len(defect), len(control)
    pi = cfg.prevalence

    def mean(items, attr):
        return _ratio(sum(getattr(s, attr) for s in items), len(items))

    def value(s: CaseStat) -> float:
        caught = sum(cfg.escape_cost_min[sev] * n for sev, n in s.caught_by_sev.items())
        return caught + cfg.valid_value_min * s.valid - cfg.noise_cost_min * (s.noise + s.unjudged)

    d_comments, c_comments = mean(defect, "comments"), mean(control, "comments")
    d_signal, c_signal = mean(defect, "signal"), mean(control, "signal")
    d_value = _ratio(sum(value(s) for s in defect), nd)
    c_value = _ratio(sum(value(s) for s in control), nc)
    # Without controls there is no measurement of behaviour on clean changes;
    # the defect cases stand in, and the report says so.
    if nc == 0:
        c_comments, c_signal = d_comments, 0.0
        c_value = -cfg.noise_cost_min * d_comments

    everything = defect + control
    total_comments = sum(s.comments for s in everything)
    return {
        "catch_rate": _ratio(sum(s.caught_w for s in defect), sum(s.weight for s in defect)),
        "catch_rate_unweighted": _ratio(
            sum(s.caught_n for s in defect), sum(s.defects for s in defect)
        ),
        "catch_at_k": _ratio(sum(s.caught_w_at_k for s in defect), sum(s.weight for s in defect)),
        "comments_per_pr": _ratio(total_comments, len(everything)),
        # Conservative: a comment nobody has ruled on is counted against the reviewer.
        "noise_per_pr": _ratio(sum(s.noise + s.unjudged for s in everything), len(everything)),
        "signal_ratio": _ratio(sum(s.signal for s in everything), total_comments),
        "signal_ratio_upper": _ratio(
            sum(s.signal + s.unjudged for s in everything), total_comments
        ),
        "unjudged_share": _ratio(sum(s.unjudged for s in everything), total_comments),
        "control_alarm_rate": mean(control, "alarm"),
        "control_comments_per_pr": mean(control, "comments"),
        "response_rate": mean(everything, "reviewed"),
        # What a team would see in production, where only `prevalence` of changes are defective.
        "field_signal_ratio": _ratio(
            pi * d_signal + (1 - pi) * c_signal, pi * d_comments + (1 - pi) * c_comments
        ),
        "net_min_per_pr": pi * d_value + (1 - pi) * c_value,
    }


METRICS_WITH_INTERVALS = (
    "catch_rate",
    "catch_rate_unweighted",
    "catch_at_k",
    "comments_per_pr",
    "noise_per_pr",
    "signal_ratio",
    "control_alarm_rate",
    "field_signal_ratio",
    "net_min_per_pr",
)
PAIRED_METRICS = ("catch_rate", "net_min_per_pr")


def score_run(
    cases: list[Case],
    findings: list[Finding],
    reviews: list[Review],
    verdicts: dict[str, Verdict],
    cfg: ScoreConfig | None = None,
) -> dict:
    cfg = cfg or ScoreConfig()
    case_map = {c.id: c for c in cases}
    units = build_units(case_map, findings, reviews, verdicts, cfg.attention_k)
    defect_ids = sorted(c.id for c in cases if c.kind == "defect")
    control_ids = sorted(c.id for c in cases if c.kind == "control")

    rng = random.Random(cfg.seed)
    d_sets = stats.resamples(len(defect_ids), cfg.bootstrap_reps, rng)
    c_sets = stats.resamples(len(control_ids), cfg.bootstrap_reps, rng)

    providers: dict[str, dict] = {}
    per_case: dict[str, dict[str, dict]] = defaultdict(dict)
    replicates: dict[str, dict[str, list[float]]] = {}
    stat_cache: dict[str, tuple[list[CaseStat], list[CaseStat]]] = {}

    for provider in sorted(units):
        d_stats = [case_stats(case_map[i], units[provider].get(i, {}), cfg) for i in defect_ids]
        c_stats = [case_stats(case_map[i], units[provider].get(i, {}), cfg) for i in control_ids]
        stat_cache[provider] = (d_stats, c_stats)
        point = aggregate(d_stats, c_stats, cfg)

        reps: dict[str, list[float]] = {m: [] for m in METRICS_WITH_INTERVALS}
        for d_idx, c_idx in zip(d_sets, c_sets, strict=True):
            agg = aggregate([d_stats[i] for i in d_idx], [c_stats[i] for i in c_idx], cfg)
            for m in METRICS_WITH_INTERVALS:
                reps[m].append(agg[m])
        replicates[provider] = reps

        latencies = [
            u.latency_s
            for trials in units[provider].values()
            for u in trials.values()
            if u.reviewed and u.latency_s is not None
        ]
        trial_counts = [len(units[provider].get(i, {})) for i in defect_ids + control_ids]
        always = any_ = 0
        for cid in defect_ids:
            trials = units[provider].get(cid, {})
            for d in case_map[cid].defects:
                got = [d.id in u.caught for u in trials.values()]
                always += bool(got) and all(got)
                any_ += any(got)

        metrics = {}
        for m, v in point.items():
            entry = {"value": v}
            if m in reps:
                entry["lo"], entry["hi"] = stats.interval(reps[m])
            metrics[m] = entry
        providers[provider] = {
            "metrics": metrics,
            "latency_median_s": statistics.median(latencies) if latencies else None,
            "trials": max(trial_counts) if trial_counts else 0,
            "units": sum(trial_counts),
            "caught_always": always,
            "caught_ever": any_,
            # Per-pull-request means that let a reader re-run the value model
            # under their own assumptions (the report does this live).
            "value_inputs": {
                "defect": _value_inputs(d_stats),
                "control": _value_inputs(c_stats),
            },
        }
        for cid, s in zip(defect_ids + control_ids, d_stats + c_stats, strict=True):
            per_case[cid][provider] = {
                "catch": s.catch_score if s.kind == "defect" else None,
                "comments": s.comments,
                "noise": s.noise + s.unjudged,
                "signal": s.signal,
                "reviewed": s.reviewed,
            }

    return {
        "config": asdict(cfg),
        "dataset": dataset_summary(cases, cfg),
        "providers": providers,
        "pairwise": pairwise(stat_cache, replicates),
        "cases": per_case,
    }


def _value_inputs(items: list[CaseStat]) -> dict:
    n = max(len(items), 1)
    return {
        "caught": {
            sev: sum(s.caught_by_sev.get(sev, 0.0) for s in items) / n for sev in SEVERITY_ORDER
        },
        "noise": sum(s.noise + s.unjudged for s in items) / n,
        "valid": sum(s.valid for s in items) / n,
        "comments": sum(s.comments for s in items) / n,
        "signal": sum(s.signal for s in items) / n,
    }


def pairwise(stat_cache, replicates) -> list[dict]:
    """Every pair of providers, on the same resampled cases."""
    names = sorted(stat_cache)
    rows = []
    for i, a in enumerate(names):
        for b in names[i + 1 :]:
            row = {"a": a, "b": b}
            for m in PAIRED_METRICS:
                diffs = [x - y for x, y in zip(replicates[a][m], replicates[b][m], strict=True)]
                lo, hi = stats.interval(diffs)
                row[m] = {
                    "diff": _nanmean(diffs),
                    "lo": lo,
                    "hi": hi,
                    "separated": bool(lo > 0 or hi < 0),
                }
            case_diffs = [
                x.catch_score - y.catch_score
                for x, y in zip(stat_cache[a][0], stat_cache[b][0], strict=True)
            ]
            row["cases_a_better"] = sum(d > 0 for d in case_diffs)
            row["cases_b_better"] = sum(d < 0 for d in case_diffs)
            row["sign_p"] = stats.sign_test(case_diffs)
            rows.append(row)
    for row, p in zip(rows, stats.holm([r["sign_p"] for r in rows]), strict=True):
        row["sign_p_holm"] = p
    return rows


def _nanmean(values: list[float]) -> float:
    clean = [v for v in values if v == v]
    return sum(clean) / len(clean) if clean else float("nan")


def dataset_summary(cases: list[Case], cfg: ScoreConfig) -> dict:
    defects = [c for c in cases if c.kind == "defect"]
    controls = [c for c in cases if c.kind == "control"]
    label_dates = sorted(c.label_date for c in defects if c.label_date)
    severities: dict[str, int] = defaultdict(int)
    anchors: dict[str, int] = defaultdict(int)
    for c in defects:
        for d in c.defects:
            severities[d.severity] += 1
            anchors[d.anchor] += 1
    n = len(defects)
    return {
        "defect_cases": n,
        "control_cases": len(controls),
        "defects": sum(len(c.defects) for c in defects),
        "repos": sorted({c.repo for c in cases}),
        "languages": sorted({c.language for c in cases}),
        "earliest_label": label_dates[0] if label_dates else None,
        "latest_label": label_dates[-1] if label_dates else None,
        "severities": {s: severities[s] for s in SEVERITY_ORDER if severities[s]},
        "anchors": dict(anchors),
        "median_days_to_fix": statistics.median(
            [
                c.evidence.days_to_fix
                for c in defects
                if c.evidence and c.evidence.days_to_fix is not None
            ]
        )
        if defects
        else None,
        # The smallest gap in catch rate this many cases can resolve, roughly.
        "resolution_pp": 100 * stats.wilson_halfwidth(n) if n else None,
        "digest": cases_digest(cases),
        "label_checks": dict(
            Counter(
                (d.check or {}).get("status", "not checked") for c in defects for d in c.defects
            ).most_common()
        ),
    }


def control_checks(
    cases: list[Case],
    findings: list[Finding],
    judged: dict[str, Verdict],
    scores: dict,
    run_meta: dict,
) -> list[dict]:
    """Did each control land where it has to? `judged` is the judges' opinion
    alone, before construction or adjudication touched it."""
    defects = {(c.id, d.id) for c in cases if c.kind == "defect" for d in c.defects}
    checks = []
    for name, info in sorted(run_meta.get("providers", {}).items()):
        if info.get("kind") != "control" or name not in scores["providers"]:
            continue
        m = scores["providers"][name]["metrics"]
        mine = [f for f in findings if f.provider == name]
        if name == "oracle":
            got = m["catch_rate"]["value"]
            checks.append(
                {
                    "control": name,
                    "expect": "every labelled defect credited",
                    "observed": f"{100 * got:.0f}% credited",
                    "ok": got == 1.0,
                    "meaning": "the judge accepts each defect's own reference description",
                }
            )
        elif name == "silent":
            checks.append(
                {
                    "control": name,
                    "expect": "no comments, no catches",
                    "observed": f"{len(mine)} comments",
                    "ok": not mine and m["catch_rate"]["value"] == 0,
                    "meaning": "saying nothing earns nothing and costs nothing",
                }
            )
        else:
            credited = {(f.case, judged[f.id].defect) for f in mine if judged[f.id].label == "hit"}
            credited &= defects
            checks.append(
                {
                    "control": name,
                    "expect": "no defect credited by any judge",
                    "observed": f"{len(credited)} of {len(defects)} defects credited",
                    "ok": not credited,
                    "false_credit": len(credited) / len(defects) if defects else 0.0,
                    "meaning": (
                        "restating the code with alarming words must not pass for a diagnosis"
                        if name == "parrot"
                        else "standing on the right line is not enough to earn credit"
                    ),
                }
            )
    return checks
