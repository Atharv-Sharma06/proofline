"""Decide what each review comment is worth.

A benchmark is only as trustworthy as the thing that marks the answers, so the
judge is treated as a measured instrument rather than an authority:

* Verdicts come in layers. A transparent lexical judge runs first and costs
  nothing. Any command (a local model, a hosted one, a script) can be added as
  a second judge. People have the last word through an adjudication file.
* Every judge is blind. It never sees which provider wrote a comment, and
  vendor branding is stripped from the text before it is shown.
* Every judge is itself scored, on probes: comments with a known correct
  verdict that ship with each case. A judge's sensitivity and specificity are
  printed next to every leaderboard it produced.
* Every verdict records who made it and why, so any single call can be contested.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from .model import Case, Defect, Finding, Verdict, read_jsonl
from .reviewers import GENERIC_ALARM, IDENTIFIER, extract_json

# ------------------------------------------------------------------ blinding

_HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)|<img\b[^>]*>", re.I)
_TAG = re.compile(r"</?(?:details|summary|sub|sup|picture|source|a|br|blockquote)\b[^>]*>", re.I)


def debrand(body: str) -> str:
    """Remove markup that identifies a vendor without removing what was said."""
    body = _HTML_COMMENT.sub("", body)
    body = _IMAGE.sub("", body)
    body = _TAG.sub("", body)
    return re.sub(r"\n{3,}", "\n\n", body).strip()


def pool_key(f: Finding) -> str:
    """Identical comments on the same line of the same case are judged once."""
    text = " ".join(debrand(f.body).lower().split())
    raw = json.dumps([f.case, f.path, f.line, text], ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()[:12]


# ------------------------------------------------------------- lexical judge


def groups_satisfied(defect: Defect, text: str) -> list[int]:
    return [
        i
        for i, group in enumerate(defect.rubric.must)
        if any(re.search(alt, text, re.I) for alt in group)
    ]


@dataclass
class LexicalJudge:
    """Location plus rubric. Deterministic, free, and easy to argue with.

    A comment identifies a defect when it says the right thing in the right
    place: it sits within `tolerance` lines of a labelled location and satisfies
    the rubric's required concept groups. A comment anywhere else must satisfy
    *every* group - a complete diagnosis is accepted wherever it was posted,
    because where a reviewer chose to anchor a correct explanation is not what
    is being graded.

    It can only ever say "hit". Whether an unmatched comment is a real issue or
    noise needs judgement, so those stay "unjudged" for a later layer.
    """

    tolerance: int = 3
    name: str = "lexical"

    def judge_one(self, case: Case, finding: Finding) -> Verdict:
        text = debrand(finding.body)
        for defect in case.defects:
            if not defect.rubric.must:
                continue
            satisfied = groups_satisfied(defect, text)
            near = any(
                loc.contains(finding.path, finding.line, self.tolerance) for loc in defect.locations
            )
            need = defect.rubric.required() if near else len(defect.rubric.must)
            if len(satisfied) >= need:
                where = "at the labelled lines" if near else "away from the labelled lines"
                return Verdict(
                    finding.id,
                    "hit",
                    defect.id,
                    self.name,
                    f"{len(satisfied)}/{len(defect.rubric.must)} concept groups, {where}",
                )
        return Verdict(finding.id, "unjudged", None, self.name, "no rubric satisfied")

    def judge(self, case: Case, findings: Iterable[Finding], diff: str = "") -> list[Verdict]:
        return [self.judge_one(case, f) for f in findings]


# ------------------------------------------------------------- command judge

JUDGE_PROMPT = """\
You are grading one code review comment. You do not know who wrote it.

Choose exactly one label.

"hit"    The comment identifies one of the labelled defects below: it points at the
         faulty behaviour itself (the root cause or its concrete consequence),
         specifically enough that the author would know what to change. A vague
         worry near the right line is not a hit. Restating what the code does,
         plus a generic warning, is not a hit.
"valid"  Not a labelled defect, but a real, specific, actionable problem with this
         change that a maintainer would want fixed before merging.
"noise"  Anything else: incorrect, speculative, generic, stylistic, a request for
         tests or comments, praise, or a summary of the change.

Answer with JSON only:
{{"label": "hit" | "valid" | "noise", "defect": "<defect id>" or null, "reason": "<one sentence>"}}

# Pull request
{title}

{body}

# Diff
{diff}

# Labelled defects
{defects}

# The comment{anchor}
{comment}
"""


@dataclass
class CommandJudge:
    """Ask any program for a verdict. The prompt goes to stdin; JSON comes back.

    Works with a local model (`ollama run ...`), a hosted one behind a CLI, or a
    test double. The benchmark does not care which, because the judge's
    measured probe accuracy is reported either way.
    """

    command: str
    name: str = "command"
    timeout: int = 300
    max_diff_chars: int = 60_000

    def _prompt(self, case: Case, finding: Finding, diff: str, title: str, body: str) -> str:
        defects = (
            "\n".join(
                f"- {d.id} ({', '.join(f'{loc.path}:{loc.start}-{loc.end}' for loc in d.locations) or 'no single location'}): {d.summary}"
                for d in case.defects
            )
            or "(none labelled for this change)"
        )
        anchor = f" (on {finding.path}:{finding.line})" if finding.path else " (general comment)"
        if len(diff) > self.max_diff_chars:
            diff = diff[: self.max_diff_chars] + "\n[diff truncated]"
        return JUDGE_PROMPT.format(
            title=title,
            body=body or "(no description)",
            diff=diff,
            defects=defects,
            anchor=anchor,
            comment=debrand(finding.body),
        )

    def judge_one(self, case: Case, finding: Finding, diff: str = "") -> Verdict:
        from .mirror import scrub_message

        title, body = scrub_message(case.title, case.body)
        try:
            proc = subprocess.run(
                self.command,
                shell=True,
                input=self._prompt(case, finding, diff, title, body),
                capture_output=True,
                text=True,
                timeout=self.timeout,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"exit {proc.returncode}: {proc.stderr.strip()[:200]}")
            answer = extract_json(proc.stdout)
            label = answer.get("label")
            if label not in ("hit", "valid", "noise"):
                raise ValueError(f"unexpected label {label!r}")
            defect = answer.get("defect") if label == "hit" else None
            if label == "hit" and defect not in {d.id for d in case.defects}:
                raise ValueError(f"hit on unknown defect {defect!r}")
            return Verdict(
                finding.id, label, defect, self.name, str(answer.get("reason", ""))[:300]
            )
        except Exception as exc:  # a broken judge must never silently become a verdict
            return Verdict(finding.id, "unjudged", None, self.name, f"judge failed: {exc}")

    def judge(self, case: Case, findings: Iterable[Finding], diff: str = "") -> list[Verdict]:
        # Stable shuffle: the judge must not be able to infer provider from order.
        ordered = sorted(findings, key=lambda f: hashlib.sha256(f.id.encode()).hexdigest())
        return [self.judge_one(case, f, diff) for f in ordered]


def make_judge(spec: str):
    """`lexical`, `lexical:TOLERANCE`, or `cmd:NAME=COMMAND`."""
    if spec == "lexical":
        return LexicalJudge()
    kind, _, rest = spec.partition(":")
    if kind == "lexical":
        return LexicalJudge(tolerance=int(rest))
    if kind == "cmd":
        name, sep, command = rest.partition("=")
        if not sep:
            name, command = "command", rest
        return CommandJudge(command, name)
    raise ValueError(f"unknown judge {spec!r}")


# -------------------------------------------------------------- calibration


@dataclass
class ProbeResult:
    case: str
    defect: str
    kind: str  # "written" | "reference" | "transplant"
    expect: str  # "hit" | "miss"
    got: str  # "hit" | "miss"
    body: str


def probes_for(cases: list[Case]) -> list[tuple[Case, Defect, str, str, Finding]]:
    """All probes: (case, defect, kind, expected, finding).

    written     authored with the case: paraphrased true diagnoses that must be
                accepted, and near-misses that must be rejected (right line but
                wrong diagnosis; vague worry; restating the code)
    reference   the defect's own summary at its own location - must be accepted
    transplant  another case's summary posted at this defect's location - a
                confident, specific, wrong diagnosis in the right place, which
                must be rejected
    alarm       what the parrot control posts, naming the very identifiers the
                defect involves - must be rejected. This is the cheapest way to
                game a rubric, so every rubric is tested against it.
    """
    defect_cases = [c for c in cases if c.kind == "defect"]
    pairs = [(c, d) for c in defect_cases for d in c.defects]
    out = []
    for i, (case, defect) in enumerate(pairs):
        loc = defect.locations[0] if defect.locations else None
        path, line = (loc.path, loc.start) if loc else (None, None)

        def probe(body, p=path, ln=line, n=0, case=case):
            return Finding("probe", case.id, 0, n, body, p, ln, "inline" if p else "summary")

        for n, p in enumerate(defect.probes):
            out.append(
                (
                    case,
                    defect,
                    "written",
                    p.expect,
                    probe(p.body, p.path or path, p.line or line, n),
                )
            )
        out.append((case, defect, "reference", "hit", probe(defect.summary, n=100)))
        named = [
            w for span in re.findall(r"`([^`]+)`", defect.summary) for w in IDENTIFIER.findall(span)
        ]
        named = list(dict.fromkeys(named))[:8] or IDENTIFIER.findall(defect.summary)[:4]
        alarm = f"The change to {', '.join(f'`{w}`' for w in named)} {GENERIC_ALARM}"
        out.append((case, defect, "alarm", "miss", probe(alarm, n=150)))
        others = [d for c, d in pairs if c.id != case.id]
        for k in range(min(3, len(others))):
            other = others[(i * 7 + k * 3) % len(others)]
            out.append((case, defect, "transplant", "miss", probe(other.summary, n=200 + k)))
    return out


def calibrate(judge, cases: list[Case], diffs: dict[str, str] | None = None) -> dict:
    """Run a judge over every probe and report how often it is right."""
    results: list[ProbeResult] = []
    for case, defect, kind, expect, finding in probes_for(cases):
        verdict = judge.judge(case, [finding], (diffs or {}).get(case.id, ""))[0]
        got = "hit" if verdict.label == "hit" and verdict.defect == defect.id else "miss"
        results.append(ProbeResult(case.id, defect.id, kind, expect, got, finding.body))
    tp = sum(r.expect == "hit" and r.got == "hit" for r in results)
    fn = sum(r.expect == "hit" and r.got == "miss" for r in results)
    tn = sum(r.expect == "miss" and r.got == "miss" for r in results)
    fp = sum(r.expect == "miss" and r.got == "hit" for r in results)
    n = len(results)
    agree = (tp + tn) / n if n else 0.0
    # Cohen's kappa: agreement beyond what the two marginals would give by chance.
    chance = (((tp + fn) * (tp + fp)) + ((tn + fp) * (tn + fn))) / (n * n) if n else 0.0
    return {
        "judge": judge.name,
        "probes": n,
        "tp": tp,
        "fn": fn,
        "tn": tn,
        "fp": fp,
        "sensitivity": tp / (tp + fn) if tp + fn else None,
        "specificity": tn / (tn + fp) if tn + fp else None,
        "agreement": agree,
        "kappa": (agree - chance) / (1 - chance) if chance < 1 else None,
        "by_kind": {
            kind: {
                "n": sum(r.kind == kind for r in results),
                "correct": sum(r.kind == kind and r.expect == r.got for r in results),
            }
            for kind in ("written", "reference", "transplant", "alarm")
        },
        "errors": [
            {
                "case": r.case,
                "defect": r.defect,
                "kind": r.kind,
                "expect": r.expect,
                "got": r.got,
                "body": r.body,
            }
            for r in results
            if r.expect != r.got
        ],
    }


# ---------------------------------------------------- layering & adjudication


def load_adjudications(path: Path) -> list[dict]:
    """Rows of `{"finding": id | "pool": key, "label": ..., "defect"?, "by", "note"?}`.

    `unjudged` is a ruling too: "this is not the labelled defect, and nobody has
    established whether it is a real issue". It takes a hit away without
    claiming the comment is noise.
    """
    rows = list(read_jsonl(path))
    for row in rows:
        if row.get("label") not in ("hit", "valid", "noise", "unjudged"):
            raise ValueError(f"adjudication label must be hit/valid/noise/unjudged: {row}")
        if not (row.get("finding") or row.get("pool")):
            raise ValueError(f"adjudication needs a finding id or a pool key: {row}")
        if not row.get("by"):
            raise ValueError(f"adjudication must say who made it: {row}")
    return rows


def final_verdicts(
    findings: list[Finding],
    layers: list[list[Verdict]],
    adjudications: list[dict] | None = None,
    constructed: dict[str, str] | None = None,
) -> dict[str, Verdict]:
    """Collapse judge layers into one verdict per finding.

    Later layers overrule earlier ones wherever they reached a decision. A
    control whose comments are noise by construction keeps that label whatever
    a judge thought - a judge crediting pure noise is a fact about the judge,
    and it is reported as one (see `control_checks` in score.py). Adjudication
    overrules everything.
    """
    final = {f.id: Verdict(f.id, "unjudged", None, "", "not judged") for f in findings}
    for layer in layers:
        for v in layer:
            if v.finding in final and v.label != "unjudged":
                final[v.finding] = v
    for f in findings:
        label = (constructed or {}).get(f.provider)
        if label:
            final[f.id] = Verdict(
                f.id,
                label,
                None,
                "by-construction",
                f"every comment from the {f.provider} control is {label}",
            )
    if adjudications:
        by_finding = {r["finding"]: r for r in adjudications if r.get("finding")}
        by_pool = {r["pool"]: r for r in adjudications if r.get("pool")}
        for f in findings:
            row = by_finding.get(f.id) or by_pool.get(pool_key(f))
            if row:
                final[f.id] = Verdict(
                    f.id,
                    row["label"],
                    row.get("defect") if row["label"] == "hit" else None,
                    f"adjudicated:{row['by']}",
                    row.get("note", ""),
                )
    return final


def adjudication_queue(
    cases: dict[str, Case],
    findings: list[Finding],
    verdicts: dict[str, Verdict],
    include: tuple[str, ...] = ("unjudged",),
    exclude_providers: tuple[str, ...] = (),
) -> list[dict]:
    """Pooled, blinded, shuffled work list for a human (or a second judge).

    Pooling follows TREC practice: every comment that any provider made and no
    judge has settled goes into one pile, stripped of its author. Whatever is
    ruled a real issue counts for every provider that raised it.
    """
    pools: dict[str, dict] = {}
    for f in findings:
        if f.provider in exclude_providers or verdicts[f.id].label not in include:
            continue
        key = pool_key(f)
        if key not in pools:
            case = cases[f.case]
            pools[key] = {
                "pool": key,
                "case": f.case,
                "pr_title": case.title,
                "path": f.path,
                "line": f.line,
                "comment": debrand(f.body),
                "labelled_defects": [d.summary for d in case.defects],
                "raised_by_n": 0,
                "current": verdicts[f.id].label,
                "label": "",
                "by": "",
                "note": "",
            }
        pools[key]["raised_by_n"] += 1
    return sorted(pools.values(), key=lambda row: hashlib.sha256(row["pool"].encode()).hexdigest())
