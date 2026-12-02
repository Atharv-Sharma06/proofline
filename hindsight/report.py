"""Render a run as one self-contained HTML page.

The page is ordered the way a sceptical reader would interrogate it: what was
measured, whether the instrument can be trusted, what it found, how sure it is,
and every individual call that produced the numbers.
"""

from __future__ import annotations

import html
import json
import math
from collections import defaultdict
from pathlib import Path

from .judge import debrand
from .mirror import scrub_message
from .model import Case, Finding, Verdict
from .run import Run

esc = html.escape


def pct(x, digits: int = 0) -> str:
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "–"
    return f"{100 * x:.{digits}f}%"


def num(x, digits: int = 1) -> str:
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "–"
    return f"{x:.{digits}f}"


def signed(x, digits: int = 1) -> str:
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "–"
    return f"{x:+.{digits}f}".replace("-", "−")


def _duration(seconds) -> str:
    if seconds is None:
        return "–"
    if seconds < 1:
        return "<1 s"
    return f"{seconds:.0f} s" if seconds < 120 else f"{seconds / 60:.0f} min"


def _is_control(scores: dict, name: str) -> bool:
    return scores["run"].get("providers", {}).get(name, {}).get("kind") == "control"


def _ordered(scores: dict) -> tuple[list[str], list[str]]:
    """(reviewers under test, controls), each by net value, best first."""

    def key(name):
        v = scores["providers"][name]["metrics"]["net_min_per_pr"]["value"]
        return -(v if v == v else -1e9)

    names = sorted(scores["providers"], key=key)
    return (
        [n for n in names if not _is_control(scores, n)],
        [n for n in names if _is_control(scores, n)],
    )


# ------------------------------------------------------------------ sections


def _header(scores: dict) -> str:
    ds = scores["dataset"]
    reviewers, _controls = _ordered(scores)
    cal = next(iter(scores.get("calibration", {}).values()), None)
    facts = [
        (str(ds["defect_cases"]), "changes later blamed for a regression"),
        (str(ds["control_cases"]), "matched changes nobody has blamed"),
        (
            f"{ds['earliest_label'] or '–'} → {ds['latest_label'] or '–'}",
            "dates the labels became public",
        ),
        (
            f"±{num(ds['resolution_pp'], 0)} pp",
            "smallest catch-rate gap this many cases can resolve",
        ),
    ]
    checks = ds.get("label_checks") or {}
    if checks:
        checked = sum(checks.values())
        facts.append(
            (
                f"{checks.get('confirmed', 0)}/{checked}",
                "labels confirmed by running the fix's own test",
            )
        )
    if cal:
        facts.append(
            (f"{cal['tp'] + cal['tn']}/{cal['probes']}", "judge probes answered correctly")
        )
    tiles = "".join(
        f'<div class="fact"><div class="fact-v">{esc(v)}</div><div class="fact-l">{esc(label)}</div></div>'
        for v, label in facts
    )
    surfaces = {scores["run"]["providers"].get(n, {}).get("kind") for n in reviewers}
    note = ""
    if "product" not in surfaces:
        note = (
            '<p class="callout"><strong>What this run is.</strong> A pilot on local reviewers: '
            "command-line tools and a static analyser, run through the same pipeline a hosted "
            "review product goes through. No vendor's GitHub App was measured here. The controls "
            "are instruments, not competitors.</p>"
        )
    return f"""
<header class="top">
  <p class="eyebrow">Hindsight · code review benchmark · run of {esc(scores["run"].get("created", "")[:10])}</p>
  <h1>Would the reviewer have stopped the bugs that shipped?</h1>
  <p class="lede">Each case replays a real change that maintainers later named as the cause of a
  regression. The reviewer sees only what existed that day. It is scored on whether it says what
  the fix later proved, and on how much else it makes a developer read.</p>
  {note}
  <div class="facts">{tiles}</div>
</header>"""


def _controls(scores: dict) -> str:
    rows = []
    for c in scores.get("controls", []):
        state = "ok" if c["ok"] else "warn"
        word = "as expected" if c["ok"] else "out of range"
        rows.append(
            f"<tr><td><code>{esc(c['control'])}</code></td><td>{esc(c['expect'])}</td>"
            f"<td>{esc(c['observed'])}</td>"
            f'<td><span class="chip {state}"><i></i>{word}</span></td>'
            f'<td class="muted">{esc(c["meaning"])}</td></tr>'
        )
    cal_rows = []
    for name, cal in scores.get("calibration", {}).items():
        kinds = " · ".join(
            f"{k} {v['correct']}/{v['n']}" for k, v in cal["by_kind"].items() if v["n"]
        )
        cal_rows.append(
            f"<tr><td><code>{esc(name)}</code></td><td class='n'>{cal['probes']}</td>"
            f"<td class='n'>{pct(cal['sensitivity'])}</td><td class='n'>{pct(cal['specificity'])}</td>"
            f"<td class='n'>{num(cal['kappa'], 2)}</td><td class='muted'>{esc(kinds)}</td></tr>"
        )
    sources = defaultdict(int)
    for s in scores.get("verdict_sources", {}).items():
        sources[s[0]] = s[1]
    total = sum(sources.values()) or 1
    words = {"none": "nobody yet", "adjudicated": "a person", "lexical": "the lexical judge"}
    src = " · ".join(
        f"{esc(words.get(k, k))} {v} ({100 * v / total:.0f}%)"
        for k, v in sorted(sources.items(), key=lambda kv: -kv[1])
    )
    warn = [c for c in scores.get("controls", []) if not c["ok"]]
    caution = ""
    if warn:
        caution = (
            '<p class="callout warn-box"><strong>Read the automatic numbers with this in mind.</strong> '
            + " ".join(
                f"The judges credited the <code>{esc(c['control'])}</code> control with {esc(c['observed'])}."
                for c in warn
            )
            + " That is the measured rate at which a comment with no insight can pass the automatic "
            "judge by standing on the right line and using the right nouns. Hits from reviewers "
            "under test should be adjudicated before a result is published.</p>"
        )
    return f"""
<section>
  <h2>Can the instrument be trusted?</h2>
  <p class="sec-lede">Before any reviewer is ranked, the benchmark is run on reviewers whose
  correct score is known in advance, and each judge is scored on comments with a known answer.</p>
  <div class="scroll"><table>
    <thead><tr><th>Control</th><th>Must show</th><th>Observed</th><th>Status</th><th>What it proves</th></tr></thead>
    <tbody>{"".join(rows)}</tbody>
  </table></div>
  {caution}
  <div class="scroll"><table>
    <thead><tr><th>Judge</th><th class="n">Probes</th><th class="n">Accepts true diagnoses</th>
    <th class="n">Rejects wrong ones</th><th class="n">κ</th><th>By probe kind</th></tr></thead>
    <tbody>{"".join(cal_rows)}</tbody>
  </table></div>
  <p class="muted small">Probes: paraphrased true diagnoses (must be accepted), near-misses on the
  same lines (must be rejected), each defect's reference description, and other defects'
  descriptions transplanted onto its lines (all must be rejected), and the parrot control's generic
  alarm naming the defect's own identifiers (must be rejected). Probes are written by the case's curator, so this
  measures a judge against the curator, not against a second opinion.
  Verdicts in this run came from: {src}.</p>
</section>"""


def _rulings(scores: dict) -> str:
    rows = []
    for name, r in sorted(scores.get("rulings", {}).items()):
        rows.append(
            f'<tr><th scope="row"><code>{esc(name)}</code></th>'
            f'<td class="n">{pct(r["catch_automatic"])}</td><td class="n"><strong>{pct(r["catch_final"])}</strong></td>'
            f'<td class="n">{r["hits_withdrawn"]}</td><td class="n">{r["hits_added"]}</td>'
            f'<td class="n">{r["valid"]}</td><td class="n">{r["noise"]}</td>'
            f'<td class="n">{r["unruled"]} of {r["comments"]}</td></tr>'
        )
    if not rows or not any(
        r["catch_automatic"] != r["catch_final"] or r["valid"] or r["noise"]
        for r in scores["rulings"].values()
    ):
        return ""
    return f"""
<section>
  <h2>What human rulings changed</h2>
  <p class="sec-lede">The automatic judge is a first pass. This is how far the people who ruled on
  its output moved the result, and how much is still open.</p>
  <div class="scroll"><table>
    <thead><tr><th>Reviewer</th><th class="n">Catch rate, automatic judge</th><th class="n">After rulings</th>
    <th class="n">Credits withdrawn</th><th class="n">Credits added</th>
    <th class="n" title="Comments ruled a real issue that the labels did not contain">Real, not labelled</th>
    <th class="n">Noise</th><th class="n">Still unruled</th></tr></thead>
    <tbody>{"".join(rows)}</tbody>
  </table></div>
</section>"""


def _notes(scores: dict) -> str:
    notes = scores["run"].get("notes") or []
    if not notes:
        return ""
    items = "".join(f"<li>{esc(n)}</li>" for n in notes)
    return f"""
<section>
  <h2>About this run</h2>
  <ul class="plain">{items}</ul>
</section>"""


def _leaderboard(scores: dict) -> str:
    k = scores["config"]["attention_k"]
    reviewers, controls = _ordered(scores)

    def row(name: str, control: bool) -> str:
        p = scores["providers"][name]
        m = p["metrics"]
        c = m["catch_rate"]
        tag = ' <span class="tag">control</span>' if control else ""
        trials = p["trials"]
        stable = ""
        if trials > 1:
            stable = f"{p['caught_always']} every run, {p['caught_ever']} in any"
        elif not control:
            stable = "one trial"
        cost = p.get("cost_usd_per_review")
        unj = m["unjudged_share"]["value"]
        unj_note = ""
        if unj == unj and unj > 0:
            # Unruled comments count against the reviewer; show how far the number could move.
            unj_note = (
                f' <span class="ci">up to {pct(m["signal_ratio_upper"]["value"])}'
                f" · {pct(unj)} unruled</span>"
            )
        return (
            f'<tr class="{"ctl" if control else ""}"><th scope="row"><code>{esc(name)}</code>{tag}</th>'
            f'<td class="n"><strong>{pct(c["value"])}</strong> <span class="ci">{pct(c["lo"])}–{pct(c["hi"])}</span></td>'
            f'<td class="n">{pct(m["catch_at_k"]["value"])}</td>'
            f'<td class="n">{num(m["noise_per_pr"]["value"], 2)} <span class="ci">{num(m["noise_per_pr"]["lo"], 1)}–{num(m["noise_per_pr"]["hi"], 1)}</span></td>'
            f'<td class="n">{pct(m["signal_ratio"]["value"])}{unj_note}</td>'
            f'<td class="n">{pct(m["field_signal_ratio"]["value"])}</td>'
            f'<td class="n">{pct(m["control_alarm_rate"]["value"])}</td>'
            f'<td class="n">{signed(m["net_min_per_pr"]["value"])} <span class="ci">{signed(m["net_min_per_pr"]["lo"])} to {signed(m["net_min_per_pr"]["hi"])}</span></td>'
            f'<td class="muted small">{esc(stable)}</td>'
            f'<td class="n">{pct(m["response_rate"]["value"])}</td>'
            f'<td class="n">{_duration(p.get("latency_median_s"))}</td>'
            f'<td class="n">{"$" + format(cost, ".3f") if cost else "–"}</td></tr>'
        )

    body = "".join(row(n, False) for n in reviewers) + "".join(row(n, True) for n in controls)
    pi = scores["config"]["prevalence"]
    return f"""
<section>
  <h2>Results</h2>
  <p class="sec-lede">Sorted by net value. Intervals are 95% bootstrap intervals over cases.
  Every catch rate sits next to what it cost the reader to get it.</p>
  <div class="scroll"><table class="board">
    <thead><tr>
      <th>Reviewer</th>
      <th class="n" title="Share of labelled defects identified, weighted by severity">Catch rate</th>
      <th class="n" title="Same, counting only the first {k} comments on each pull request">Catch@{k}</th>
      <th class="n" title="Comments per pull request that were noise or not yet ruled on">Noise / PR</th>
      <th class="n" title="Share of comments that were a labelled defect or an adjudicated real issue">Signal</th>
      <th class="n" title="Signal ratio re-weighted to {pct(pi)} of pull requests being defective">Signal in the field</th>
      <th class="n" title="Share of unblamed changes that drew at least one comment not ruled a real issue">Alarm on clean PRs</th>
      <th class="n" title="Minutes saved per pull request under the stated assumptions">Net min / PR</th>
      <th>Run to run</th>
      <th class="n" title="Share of pull requests on which the reviewer responded at all">Responded</th>
      <th class="n" title="Median time from opening the pull request to the first response">Median time</th>
      <th class="n">Cost / review</th>
    </tr></thead>
    <tbody>{body}</tbody>
  </table></div>
  <p class="muted small">Catch@{k}: what a developer who reads only the first {k} comments would have learned.
  Signal in the field: the signal ratio a team would see if {pct(pi)} of its pull requests carried a
  defect of this grade, using behaviour on the unblamed changes for the rest. Unruled comments count
  as noise until someone rules on them.</p>
</section>"""


def _frontier(scores: dict) -> str:
    """Scatter: noise per PR (x) against catch rate (y). Identity is by direct label."""
    reviewers, controls = _ordered(scores)
    pts = []
    for name in reviewers + controls:
        m = scores["providers"][name]["metrics"]
        x, y = m["noise_per_pr"]["value"], m["catch_rate"]["value"]
        if x != x or y != y:
            continue
        pts.append(
            {
                "name": name,
                "x": x,
                "y": y,
                "control": name in controls,
                "xlo": m["noise_per_pr"]["lo"],
                "xhi": m["noise_per_pr"]["hi"],
                "ylo": m["catch_rate"]["lo"],
                "yhi": m["catch_rate"]["hi"],
            }
        )
    if not pts:
        return ""
    W, H, L, R, T, B = 720, 380, 56, 24, 18, 46
    # Scale the noise axis to the reviewers under test. A control that is far
    # noisier is pinned to the right edge and labelled with its value, so it
    # cannot flatten the part of the chart people came to read.
    tested = [p for p in pts if not p["control"]] or pts
    reach = max(p["xhi"] if p["xhi"] == p["xhi"] else p["x"] for p in tested)
    xmax = max(1.0, 2.5 * reach)
    step = 0.25 if xmax <= 1 else 0.5 if xmax <= 2 else 1 if xmax <= 5 else 2 if xmax <= 10 else 5
    xmax = math.ceil(xmax / step) * step
    for p in pts:
        p["off"] = p["x"] > xmax
        if p["off"]:
            p["label"] = f"{p['name']} ({num(p['x'], 1)}) →"
            p["x"] = p["xlo"] = p["xhi"] = xmax
        else:
            p["label"] = p["name"]

    def sx(v):
        return L + (W - L - R) * (v / xmax)

    def sy(v):
        return T + (H - T - B) * (1 - v)

    grid = []
    for i in range(0, 101, 25):
        y = sy(i / 100)
        grid.append(f'<line class="grid" x1="{L}" x2="{W - R}" y1="{y:.1f}" y2="{y:.1f}"/>')
        grid.append(f'<text class="tick" x="{L - 8}" y="{y + 4:.1f}" text-anchor="end">{i}%</text>')
    v = 0
    while v <= xmax + 1e-9:
        x = sx(v)
        grid.append(
            f'<text class="tick" x="{x:.1f}" y="{H - B + 18}" text-anchor="middle">{v:g}</text>'
        )
        v += step

    boxes: list[tuple[float, float, float, float]] = []

    def free(box):
        return all(box[2] < b[0] or box[0] > b[2] or box[3] < b[1] or box[1] > b[3] for b in boxes)

    for p in pts:
        cx, cy = sx(p["x"]), sy(p["y"])
        boxes.append((cx - 9, cy - 9, cx + 9, cy + 9))
    marks, labels = [], []
    for p in sorted(pts, key=lambda p: (p["control"], -p["y"])):
        cx, cy = sx(p["x"]), sy(p["y"])
        cls = "ctl" if p["control"] else "rev"
        marks.append(
            f'<line class="whisk {cls}" x1="{cx:.1f}" x2="{cx:.1f}" y1="{sy(p["ylo"]):.1f}" y2="{sy(p["yhi"]):.1f}"/>'
            f'<line class="whisk {cls}" x1="{sx(max(p["xlo"], 0)):.1f}" x2="{sx(min(p["xhi"], xmax)):.1f}" y1="{cy:.1f}" y2="{cy:.1f}"/>'
        )
        m = scores["providers"][p["name"]]["metrics"]
        tip = (
            f"{p['name']}: catch {pct(p['y'])} ({pct(p['ylo'])}–{pct(p['yhi'])}), "
            f"noise {num(m['noise_per_pr']['value'], 2)} per PR"
        )
        marks.append(
            f'<g class="pt" tabindex="0" data-tip="{esc(tip)}">'
            f'<circle class="hit" cx="{cx:.1f}" cy="{cy:.1f}" r="14"/>'
            f'<circle class="dot {cls}" cx="{cx:.1f}" cy="{cy:.1f}" r="6"/><title>{esc(tip)}</title></g>'
        )
        w, h = 7.0 * len(p["label"]) + 6, 16
        # Try beside the point first, then step upward; a label that ends up
        # away from its point gets a leader line.
        candidates = [
            (bx, cy + dy, anchor)
            for dy in (-25, -8, 10, -46, -65, -84)
            for bx, anchor in ((cx + 12, "start"), (cx - 12 - w, "end"), (cx - w / 2, "middle"))
            if not (anchor == "middle" and dy in (-8, -25))
        ]

        def fits(c, w=w, h=h):
            return (
                c[0] >= L - 2
                and c[0] + w <= W - 2
                and c[1] >= 2
                and c[1] + h <= H - B
                and free((c[0], c[1], c[0] + w, c[1] + h))
            )

        bx, by, anchor = next((c for c in candidates if fits(c)), candidates[0])
        boxes.append((bx, by, bx + w, by + h))
        if by + h < cy - 14:
            lx = {"start": bx + 6, "end": bx + w - 6, "middle": bx + w / 2}[anchor]
            labels.append(
                f'<line class="leader" x1="{cx:.1f}" y1="{cy - 8:.1f}" x2="{lx:.1f}" y2="{by + h:.1f}"/>'
            )
        tx = {"start": bx + 2, "end": bx + w - 2, "middle": bx + w / 2}[anchor]
        labels.append(
            f'<text class="lbl" x="{tx:.1f}" y="{by + 12:.1f}" text-anchor="{anchor}">{esc(p["label"])}</text>'
        )
    return f"""
<section>
  <h2>The trade a team is actually making</h2>
  <p class="sec-lede">Up is more of the shipped bugs caught. Right is more for a developer to wade
  through. The useful corner is top left. Whiskers are 95% intervals. The axis is scaled to the
  reviewers under test; a control that is noisier than the axis reaches is pinned to the right edge.</p>
  <figure class="viz">
    <div class="legend"><span><i class="k rev"></i>Reviewer under test</span><span><i class="k ctl"></i>Control</span></div>
    <svg viewBox="0 0 {W} {H}" role="img" aria-label="Catch rate against noise per pull request">
      {"".join(grid)}
      <line class="axis" x1="{L}" x2="{W - R}" y1="{sy(0):.1f}" y2="{sy(0):.1f}"/>
      <text class="axt" x="{(L + W - R) / 2:.0f}" y="{H - 6}" text-anchor="middle">Noise comments per pull request</text>
      <text class="axt" x="14" y="{(T + H - B) / 2:.0f}" text-anchor="middle" transform="rotate(-90 14 {(T + H - B) / 2:.0f})">Catch rate (severity-weighted)</text>
      {"".join(marks)}{"".join(labels)}
    </svg>
  </figure>
</section>"""


def _value(scores: dict) -> str:
    cfg = scores["config"]
    return f"""
<section>
  <h2>Does it pay for itself? Bring your own assumptions</h2>
  <p class="sec-lede">A ranking that collapses catches and noise into one number is making a claim
  about what a developer's attention and an escaped bug are worth. Those are yours to set. The
  break-even column needs only one of them: it is the most a noise comment may cost before the
  reviewer is a net loss.</p>
  <div class="controls">
    <label for="prev">Pull requests that carry a real defect
      <output id="prev-out">{pct(cfg["prevalence"])}</output>
      <input id="prev" type="range" min="1" max="50" step="1" value="{round(100 * cfg["prevalence"])}">
    </label>
    <label for="noise">Minutes lost to each noise comment
      <output id="noise-out">{cfg["noise_cost_min"]:g} min</output>
      <input id="noise" type="range" min="0" max="30" step="0.5" value="{cfg["noise_cost_min"]:g}">
    </label>
  </div>
  <div id="value-bars" class="bars" aria-live="polite"></div>
  <p class="muted small">Net minutes per pull request = prevalence × (escape cost of defects caught)
  − minutes lost to noise, with noise measured separately on defective and on unblamed changes.
  Escape cost by severity: {", ".join(f"{k} {v:g} min" for k, v in cfg["escape_cost_min"].items())}.
  A real issue outside the labels is worth {cfg["valid_value_min"]:g} min. These are assumptions, not measurements.</p>
</section>"""


def _pairwise(scores: dict) -> str:
    rows = []
    for r in scores.get("pairwise", []):
        if _is_control(scores, r["a"]) or _is_control(scores, r["b"]):
            continue
        c, n = r["catch_rate"], r["net_min_per_pr"]

        def verdict(m, a=r["a"], b=r["b"]):
            if not m["separated"]:
                return '<span class="chip neutral"><i></i>cannot tell apart</span>'
            return f'<span class="chip ok"><i></i>{esc(a if m["diff"] > 0 else b)} ahead</span>'

        rows.append(
            f"<tr><td><code>{esc(r['a'])}</code> vs <code>{esc(r['b'])}</code></td>"
            f'<td class="n">{signed(100 * c["diff"], 0)} pp <span class="ci">{signed(100 * c["lo"], 0)} to {signed(100 * c["hi"], 0)}</span></td>'
            f"<td>{verdict(c)}</td>"
            f'<td class="n">{signed(n["diff"])} <span class="ci">{signed(n["lo"])} to {signed(n["hi"])}</span></td>'
            f"<td>{verdict(n)}</td>"
            f'<td class="n">{r["cases_a_better"]} / {r["cases_b_better"]}</td>'
            f'<td class="n">{num(r["sign_p_holm"], 2)}</td></tr>'
        )
    if not rows:
        return ""
    return f"""
<section>
  <h2>Which differences are real?</h2>
  <p class="sec-lede">Each pair is compared on the same resampled cases. A pair is called only when
  the 95% interval of the difference excludes zero.</p>
  <div class="scroll"><table>
    <thead><tr><th>Pair</th><th class="n">Catch rate, first − second</th><th></th>
    <th class="n">Net min / PR, first − second</th><th></th>
    <th class="n" title="Cases where one side caught more than the other">Cases won</th>
    <th class="n" title="Exact sign test on per-case catch, Holm-adjusted across pairs">p</th></tr></thead>
    <tbody>{"".join(rows)}</tbody>
  </table></div>
</section>"""


def _grid(scores: dict, cases: list[Case]) -> str:
    reviewers, _ = _ordered(scores)
    if not reviewers:
        return ""
    defect_cases = [c for c in cases if c.kind == "defect"]

    def difficulty(c):
        return sum(scores["cases"][c.id].get(r, {}).get("catch") or 0 for r in reviewers)

    head = "".join(f'<th class="rot"><span>{esc(r)}</span></th>' for r in reviewers)
    rows = []
    for c in sorted(defect_cases, key=lambda c: (-difficulty(c), c.id)):
        title, _ = scrub_message(c.title, c.body)
        sev = c.defects[0].severity
        cells = []
        for r in reviewers:
            v = scores["cases"][c.id].get(r, {}).get("catch")
            trials = scores["providers"][r]["trials"] or 1
            step = 0 if not v else 1 if v < 0.34 else 2 if v < 0.67 else 3 if v < 0.999 else 4
            text = "" if step in (0, 4) or trials == 1 else f"{round(v * trials)}/{trials}"
            tip = (
                f"{r} on “{title}”: caught in {pct(v or 0)} of {trials} trial(s), severity-weighted"
            )
            cells.append(
                f'<td class="cell s{step}" tabindex="0" data-tip="{esc(tip)}" title="{esc(tip)}">{text}</td>'
            )
        rows.append(
            f'<tr><th scope="row"><a href="#case-{esc(c.id)}">{esc(title)}</a>'
            f'<span class="sev {esc(sev)}">{esc(sev)}</span></th>{"".join(cells)}</tr>'
        )
    nobody = sum(difficulty(c) == 0 for c in defect_cases)
    return f"""
<section>
  <h2>Case by case</h2>
  <p class="sec-lede">One row per regression, easiest first. {nobody} of {len(defect_cases)} were
  caught by no reviewer in any trial: that is where the field's headroom is.</p>
  <div class="scroll"><table class="heat">
    <thead><tr><th>Change under review</th>{head}</tr></thead>
    <tbody>{"".join(rows)}</tbody>
  </table></div>
  <div class="legend"><span>Share of trials in which the defect was identified</span>
    <span><i class="sw s0"></i>never</span><span><i class="sw s2"></i>some</span><span><i class="sw s4"></i>every trial</span></div>
</section>"""


def _dataset(scores: dict, mining: dict | None) -> str:
    ds = scores["dataset"]
    sev = " · ".join(f"{k} {v}" for k, v in ds["severities"].items())
    anchors = " · ".join(f"{k} {v}" for k, v in ds["anchors"].items())
    rate = ""
    if mining and mining.get("attribution_rate"):
        r = mining["attribution_rate"]
        rate = (
            f"<li><strong>Base rate.</strong> In {esc(r['window'][0][:4])}, {r['blamed']} of {r['changes']} "
            f"changes to shipped code ({pct(r['rate'], 1)}) were later named as the cause of a regression. "
            "That is a floor on how often a merged change is defective, and it anchors the prevalence "
            "assumption used above.</li>"
        )
    skipped = ""
    if mining and mining.get("skipped"):
        skipped = (
            "<li><strong>Not every attribution becomes a case.</strong> Skipped while mining: "
            + esc("; ".join(f"{v} {k.replace('-', ' ')}" for k, v in mining["skipped"].items()))
            + ". Two more were set aside in curation and are kept, with reasons, in <code>cases/pending/</code>.</li>"
        )
    return f"""
<section>
  <h2>What the cases are</h2>
  <ul class="plain">
    <li><strong>Source.</strong> {esc(", ".join(ds["repos"]))} ({esc(", ".join(ds["languages"]))}).
    A change is a defect case only when a later commit by the maintainers names it as the cause of a regression.</li>
    <li><strong>Labels.</strong> {ds["defects"]} defects in {ds["defect_cases"]} changes. Severity: {esc(sev)}.
    Median {num(ds["median_days_to_fix"], 0)} days from merge to fix.</li>
    <li><strong>Where the bug is.</strong> Located from the fix itself: {esc(anchors)}.</li>
    {_label_check_line(ds)}
    <li><strong>Freshness.</strong> Every label became public between {esc(ds["earliest_label"] or "–")} and
    {esc(ds["latest_label"] or "–")}. A reviewer whose model was trained before that has seen the code but not the verdict on it.</li>
    {rate}{skipped}
    <li><strong>Controls.</strong> {ds["control_cases"]} changes of matching size that nobody has blamed, reverted or
    rewritten since. Comments on them are adjudicated, not assumed wrong.</li>
  </ul>
</section>"""


CHECK_WORDS = {
    "confirmed": "confirmed: the fix's test fails on the change and passes on its parent",
    "different-failure": "fail on the parent too, with a different error, because the test also covers behaviour the change added",
    "fails-before": "fail on the parent with the same error, so the test cannot isolate the change",
    "skipped": "need a database other than SQLite",
    "cannot-run": "could not be loaded on the change's tree",
    "not-reproduced": "pass on the change: the label is in doubt",
    "no-test": "came with no test",
    "broken": "do not pass even on the fix here",
    "not checked": "have not been checked",
}


def _label_check_line(ds: dict) -> str:
    checks = ds.get("label_checks") or {}
    if not checks:
        return ""
    parts = [f"{n} {esc(CHECK_WORDS.get(status, status))}" for status, n in checks.items()]
    return (
        "<li><strong>Labels are tested, not only read.</strong> Each fix's own regression test was run "
        "on the fix, on the change, and on the change's parent (<code>hindsight check-labels</code>). "
        "Of the labels: "
        + "; ".join(parts)
        + ". Every result that is not a plain confirmation carries "
        "a curator's note in its case file.</li>"
    )


LABEL_WORDS = {
    "hit": "found the defect",
    "valid": "real issue, not labelled",
    "noise": "noise",
    "unjudged": "not yet ruled",
}
LABEL_CLASS = {"hit": "ok", "valid": "info", "noise": "bad", "unjudged": "neutral"}


def _details(
    scores: dict,
    cases: list[Case],
    findings: list[Finding],
    verdicts: dict[str, Verdict],
    withheld: dict[str, str] | None = None,
) -> str:
    withheld = withheld or {}
    reviewers, controls = _ordered(scores)
    by_case: dict[str, dict[str, list[Finding]]] = defaultdict(lambda: defaultdict(list))
    for f in findings:
        by_case[f.case][f.provider].append(f)
    blocks = []
    for c in sorted(cases, key=lambda c: (c.kind != "defect", c.id)):
        title, _ = scrub_message(c.title, c.body)
        parts = []
        if c.kind == "defect":
            ev = c.evidence
            fix_url = f"{c.repo}/commit/{ev.fix_sha}"
            for d in c.defects:
                where = ", ".join(
                    f"{loc.path}:{loc.start}" + (f"–{loc.end}" if loc.end != loc.start else "")
                    for loc in d.locations
                )
                check = ""
                if d.check:
                    failure = d.check.get("failure") or d.check.get("detail") or ""
                    check = (
                        f'<div class="muted small">Label check: {esc(d.check["status"])}'
                        + (f" · {esc(failure[:220])}" if failure else "")
                        + "</div>"
                    )
                parts.append(
                    f'<div class="truth"><span class="sev {esc(d.severity)}">{esc(d.severity)}</span> '
                    f"<strong>{esc(d.id)}</strong> {esc(d.summary)}"
                    f'<div class="muted small">{esc(where)} · located by {esc(d.anchor)}</div>'
                    f"{check}</div>"
                )
            parts.append(
                f'<p class="muted small">Evidence: <a href="{esc(fix_url)}">{esc(ev.fix_subject)}</a> '
                f"({esc(ev.fix_date)}, {ev.days_to_fix} days after merge). “{esc(ev.quote)}”</p>"
            )
        else:
            parts.append(
                '<p class="muted small">Unblamed change. Nothing is labelled; comments here were adjudicated.</p>'
            )
        for name in reviewers:
            items = sorted(by_case[c.id].get(name, []), key=lambda f: (f.trial, f.order))
            if not items:
                parts.append(
                    f'<div class="prov"><code>{esc(name)}</code> <span class="muted">no comments</span></div>'
                )
                continue
            rows = []
            for f in items:
                v = verdicts[f.id]
                body = f"Withheld: {withheld[f.id]}." if f.id in withheld else debrand(f.body)
                where = f"{f.path}:{f.line}" if f.path else "general"
                rows.append(
                    f'<li><span class="chip {LABEL_CLASS[v.label]}"><i></i>{LABEL_WORDS[v.label]}</span> '
                    f'<span class="muted small">trial {f.trial + 1} · {esc(where)} · ruled by {esc(v.source or "nobody")}</span>'
                    f'<div class="cbody">{esc(body)}</div>'
                    + (
                        f'<div class="muted small">Why: {esc(v.reason)}</div>'
                        if v.reason and f.id not in withheld
                        else ""
                    )
                    + "</li>"
                )
            parts.append(
                f'<div class="prov"><code>{esc(name)}</code><ul class="comments">{"".join(rows)}</ul></div>'
            )
        ctl = ", ".join(f"{n} {len(by_case[c.id].get(n, []))}" for n in controls)
        if ctl:
            parts.append(f'<p class="muted small">Control comment counts: {esc(ctl)}.</p>')
        kind = "regression" if c.kind == "defect" else "unblamed"
        blocks.append(
            f'<details id="case-{esc(c.id)}"><summary><span class="tag">{kind}</span> {esc(title)} '
            f'<span class="muted small">{esc(c.id)} · +{c.stats.get("code_additions", 0)} lines in {c.stats.get("files", 0)} files</span></summary>'
            f"{''.join(parts)}</details>"
        )
    return f"""
<section>
  <h2>Every call, open to challenge</h2>
  <p class="sec-lede">Each comment from each reviewer under test, with the verdict it received, who
  gave it and why. A verdict you disagree with is one line in <code>adjudication.jsonl</code>; re-scoring takes seconds.</p>
  {"".join(blocks)}
</section>"""


# --------------------------------------------------------------------- page

CSS = """
/* Layout: one reading column, tables and figures allowed to scroll inside it. */
:root{
  --bg:#f6f7f9; --surface:#ffffff; --ink:#15181d; --ink-2:#5b6470; --line:#e2e5ea; --line-2:#c5cad2;
  --accent:#257de0; --ctl:#8a929e; --pos:#257de0; --neg:#dc3c3d;
  --good:#0aac23; --warn:#fbb315; --crit:#dc3c3d; --info:#00b894; --wash:#eef1f5;
  --s1:#b6d5f8; --s2:#6aabf1; --s3:#257de0; --s4:#0f4a96; --s-ink-lo:#15181d; --s-ink-hi:#ffffff;
  --sans:"IBM Plex Sans",system-ui,-apple-system,"Segoe UI",sans-serif;
  --mono:"IBM Plex Mono",ui-monospace,"SF Mono",Menlo,Consolas,monospace;
}
@media (prefers-color-scheme: dark){ :root:not([data-theme="light"]){
  --bg:#0d0f12; --surface:#16191e; --ink:#eceef1; --ink-2:#9aa3af; --line:#2a2f37; --line-2:#444b56;
  --accent:#338ced; --ctl:#7c8591; --pos:#338ced; --neg:#eb6263;
  --good:#0aac23; --warn:#fbb315; --crit:#eb6263; --info:#00a888; --wash:#1d2127;
  --s1:#0e3d7e; --s2:#1757ac; --s3:#338ced; --s4:#9dc8f7; --s-ink-lo:#ffffff; --s-ink-hi:#0b0b0b;
  color-scheme:dark } }
:root[data-theme="dark"]{
  --bg:#0d0f12; --surface:#16191e; --ink:#eceef1; --ink-2:#9aa3af; --line:#2a2f37; --line-2:#444b56;
  --accent:#338ced; --ctl:#7c8591; --pos:#338ced; --neg:#eb6263;
  --good:#0aac23; --warn:#fbb315; --crit:#eb6263; --info:#00a888; --wash:#1d2127;
  --s1:#0e3d7e; --s2:#1757ac; --s3:#338ced; --s4:#9dc8f7; --s-ink-lo:#ffffff; --s-ink-hi:#0b0b0b;
  color-scheme:dark }
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 var(--sans)}
.page{max-width:1080px;margin:0 auto;padding-block:36px 72px;
  padding-left:max(16px,env(safe-area-inset-left,0px));padding-right:max(16px,env(safe-area-inset-right,0px));
  display:flex;flex-direction:column;gap:44px}
h1{font-size:clamp(26px,4.2vw,38px);line-height:1.12;letter-spacing:-.015em;margin:6px 0 12px;font-weight:600;text-wrap:balance;max-width:22ch}
h2{font-size:20px;line-height:1.25;margin:0 0 6px;font-weight:600;text-wrap:balance}
section{display:flex;flex-direction:column;gap:14px;min-width:0}
.eyebrow{font:500 12px/1.4 var(--mono);letter-spacing:.06em;text-transform:uppercase;color:var(--ink-2);margin:0}
.lede{font-size:17px;max-width:66ch;margin:0;color:var(--ink)}
.sec-lede{max-width:70ch;margin:0;color:var(--ink-2)}
.muted{color:var(--ink-2)} .small{font-size:13px}
code{font:13px/1.4 var(--mono)}
a{color:inherit;text-decoration-color:var(--line-2);text-underline-offset:3px}
a:hover{text-decoration-color:var(--accent)}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.callout{margin:14px 0 0;padding:12px 14px;background:var(--wash);border-left:3px solid var(--line-2);max-width:74ch}
.warn-box{border-left-color:var(--warn)}
.facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:1px;background:var(--line);border:1px solid var(--line);margin-top:22px}
.fact{background:var(--surface);padding:14px 16px}
.fact-v{font:600 19px/1.2 var(--sans);font-variant-numeric:tabular-nums}
.fact-l{font-size:13px;color:var(--ink-2);margin-top:4px}
.scroll{overflow-x:auto;background:var(--surface);border:1px solid var(--line)}
table{border-collapse:collapse;width:100%;font-size:14px}
th,td{padding:9px 12px;text-align:left;border-bottom:1px solid var(--line);vertical-align:top}
tbody tr:last-child>*{border-bottom:0}
thead th{font-weight:500;font-size:12.5px;color:var(--ink-2);white-space:nowrap;background:var(--surface)}
th[scope=row]{font-weight:400}
.board th[scope=row],td>code:only-child{white-space:nowrap}
.board .ci{display:block;margin-left:0}
.board td,.board th{padding-left:9px;padding-right:9px}
.board td.small{white-space:nowrap}
.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.ci{color:var(--ink-2);font-size:12px;margin-left:4px}
tr.ctl>*{color:var(--ink-2)} tr.ctl strong{font-weight:500}
.tag{font:500 11px/1 var(--mono);text-transform:uppercase;letter-spacing:.05em;color:var(--ink-2);border:1px solid var(--line-2);padding:2px 5px;border-radius:3px;margin-left:6px;white-space:nowrap}
.chip{display:inline-flex;align-items:center;gap:6px;font-size:12.5px;white-space:nowrap}
.chip i{width:8px;height:8px;border-radius:50%;background:var(--ctl);flex:none}
.chip.ok i{background:var(--good)} .chip.warn i{background:var(--warn)} .chip.bad i{background:var(--crit)} .chip.info i{background:var(--info)}
.viz{margin:0;background:var(--surface);border:1px solid var(--line);padding:14px 14px 6px}
.viz svg{display:block;width:100%;height:auto;overflow:visible}
.grid{stroke:var(--line);stroke-width:1} .axis{stroke:var(--line-2);stroke-width:1}
.tick,.axt{fill:var(--ink-2);font:12px var(--sans)} .lbl{fill:var(--ink);font:12.5px var(--mono)}
.dot{stroke:var(--surface);stroke-width:2} .dot.rev{fill:var(--accent)} .dot.ctl{fill:var(--ctl)}
.whisk{stroke-width:1.5;opacity:.45} .whisk.rev{stroke:var(--accent)} .whisk.ctl{stroke:var(--ctl)}
.leader{stroke:var(--line-2);stroke-width:1}
.hit{fill:transparent} .pt{cursor:default} .pt:focus-visible .dot,.pt:hover .dot{stroke:var(--ink)}
.legend{display:flex;flex-wrap:wrap;gap:6px 18px;font-size:13px;color:var(--ink-2);align-items:center}
.legend .k{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:6px;vertical-align:-1px}
.k.rev{background:var(--accent)} .k.ctl{background:var(--ctl)}
.sw{display:inline-block;width:14px;height:14px;margin-right:6px;vertical-align:-2px;border-radius:2px}
.controls{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:14px 28px}
.controls label{display:grid;grid-template-columns:1fr auto;gap:4px 10px;font-size:14px;align-items:baseline}
.controls output{font:600 14px var(--mono);font-variant-numeric:tabular-nums}
.controls input{grid-column:1/-1;width:100%;accent-color:var(--accent)}
.bars{display:grid;gap:8px;background:var(--surface);border:1px solid var(--line);padding:16px}
.bar-row{display:grid;grid-template-columns:minmax(120px,190px) minmax(0,1fr) minmax(150px,auto);gap:12px;align-items:center;font-size:13.5px}
.bar-name{font-family:var(--mono);font-size:13px;overflow-wrap:anywhere}
.bar-track{position:relative;height:18px}
.bar-zero{position:absolute;top:-3px;bottom:-3px;width:1px;background:var(--line-2)}
.bar-fill{position:absolute;top:0;height:18px;background:var(--pos);border-radius:0 4px 4px 0}
.bar-fill.neg{background:var(--neg);border-radius:4px 0 0 4px}
.bar-val{font-variant-numeric:tabular-nums;white-space:nowrap}
.bar-be{color:var(--ink-2);font-size:12.5px;white-space:nowrap}
@media (max-width:640px){.bar-row{grid-template-columns:1fr;gap:3px;padding-bottom:6px}}
.heat th[scope=row]{min-width:240px;max-width:440px}
.heat .rot{vertical-align:bottom;text-align:center;padding:8px 4px;white-space:nowrap}
.heat .rot span{font:12px var(--mono);color:var(--ink)}
.cell{text-align:center;min-width:58px;font:600 12px var(--mono);border:2px solid var(--surface);border-bottom:2px solid var(--surface)}
.cell.s0{background:var(--wash)} .cell.s1{background:var(--s1);color:var(--s-ink-lo)} .cell.s2{background:var(--s2);color:var(--s-ink-lo)}
.cell.s3{background:var(--s3);color:#fff} .cell.s4{background:var(--s4);color:var(--s-ink-hi)}
.sw.s0{background:var(--wash);border:1px solid var(--line-2)} .sw.s2{background:var(--s2)} .sw.s4{background:var(--s4)}
.sev{font:500 11px/1 var(--mono);text-transform:uppercase;letter-spacing:.04em;padding:2px 5px;border-radius:3px;border:1px solid var(--line-2);color:var(--ink-2);margin-left:8px;white-space:nowrap}
.sev.critical,.sev.high{border-color:var(--crit);color:var(--ink)}
.plain{margin:0;padding-left:18px;display:grid;gap:8px;max-width:78ch}
details{background:var(--surface);border:1px solid var(--line);padding:0 14px}
details+details{margin-top:-15px}
summary{cursor:pointer;padding:11px 0;font-weight:500}
summary .tag{margin:0 8px 0 0}
details[open]{padding-bottom:12px}
.truth{padding:10px 12px;background:var(--wash);margin:6px 0}
.truth .sev{margin:0 6px 0 0}
.prov{margin-top:12px}
.comments{list-style:none;margin:6px 0 0;padding:0;display:grid;gap:10px}
.comments li{border-left:2px solid var(--line-2);padding-left:12px;min-width:0}
.cbody{white-space:pre-wrap;overflow-wrap:anywhere;margin:4px 0;max-width:86ch}
#tip{position:fixed;z-index:20;pointer-events:none;background:var(--ink);color:var(--bg);font-size:12.5px;padding:6px 9px;border-radius:4px;max-width:320px}
footer{color:var(--ink-2);font-size:13px;border-top:1px solid var(--line);padding-top:16px;overflow-wrap:anywhere}
@media (prefers-reduced-motion:no-preference){.bar-fill{transition:left .18s ease,width .18s ease}}
"""

JS = r"""
(function(){
  var data = JSON.parse(document.getElementById('hs-data').textContent);
  var prev = document.getElementById('prev'), noise = document.getElementById('noise');
  var box = document.getElementById('value-bars');
  function fmt(v){ return (v>=0?'+':'−') + Math.abs(v).toFixed(1); }
  function compute(pi, n){
    return data.providers.map(function(p){
      var gain = 0;
      Object.keys(data.escape).forEach(function(s){ gain += (p.d.caught[s]||0) * data.escape[s]; });
      var good = pi*(gain + data.valid*p.d.valid) + (1-pi)*(data.valid*p.c.valid);
      var noisy = pi*p.d.noise + (1-pi)*p.c.noise;
      return {name:p.name, control:p.control, net: good - n*noisy, be: noisy>0 ? good/noisy : null, good: good};
    }).sort(function(a,b){ return (a.control-b.control) || (b.net-a.net); });
  }
  function render(){
    var pi = prev.value/100, n = parseFloat(noise.value);
    document.getElementById('prev-out').textContent = prev.value + '%';
    document.getElementById('noise-out').textContent = n + ' min';
    var rows = compute(pi, n);
    var lo = Math.min(0, Math.min.apply(null, rows.map(function(r){return r.net;})));
    var hi = Math.max(0, Math.max.apply(null, rows.map(function(r){return r.net;})));
    var span = (hi - lo) || 1, zero = (0 - lo)/span*100;
    box.textContent = '';
    rows.forEach(function(r){
      var row = document.createElement('div'); row.className = 'bar-row';
      var name = document.createElement('div'); name.className = 'bar-name';
      name.textContent = r.name + (r.control ? '  (control)' : '');
      var track = document.createElement('div'); track.className = 'bar-track';
      var z = document.createElement('div'); z.className = 'bar-zero'; z.style.left = zero + '%';
      var fill = document.createElement('div'); fill.className = 'bar-fill' + (r.net<0 ? ' neg' : '');
      var w = Math.abs(r.net)/span*100;
      fill.style.left = (r.net<0 ? zero - w : zero) + '%'; fill.style.width = w + '%';
      track.appendChild(fill); track.appendChild(z);
      var val = document.createElement('div');
      var v = document.createElement('span'); v.className = 'bar-val'; v.textContent = fmt(r.net) + ' min / PR';
      var be = document.createElement('div'); be.className = 'bar-be';
      be.textContent = r.be === null ? (r.good>0 ? 'no noise to pay for' : 'nothing gained, nothing lost')
        : (r.good<=0 ? 'never pays for itself' : 'breaks even at ' + r.be.toFixed(1) + ' min per noise comment');
      val.appendChild(v); val.appendChild(be);
      row.appendChild(name); row.appendChild(track); row.appendChild(val); box.appendChild(row);
    });
  }
  prev.addEventListener('input', render); noise.addEventListener('input', render); render();

  var tip = document.getElementById('tip');
  function show(e){
    var t = e.currentTarget.getAttribute('data-tip'); if(!t) return;
    tip.textContent = t; tip.hidden = false;
    var r = e.currentTarget.getBoundingClientRect();
    var x = (e.clientX || r.left + r.width/2) + 12, y = (e.clientY || r.top) + 14;
    tip.style.left = Math.min(x, window.innerWidth - tip.offsetWidth - 8) + 'px';
    tip.style.top = Math.min(y, window.innerHeight - tip.offsetHeight - 8) + 'px';
  }
  function hide(){ tip.hidden = true; }
  Array.prototype.forEach.call(document.querySelectorAll('[data-tip]'), function(el){
    el.addEventListener('pointermove', show); el.addEventListener('focus', show);
    el.addEventListener('pointerleave', hide); el.addEventListener('blur', hide);
  });
  function openTarget(){
    var el = location.hash && document.getElementById(location.hash.slice(1));
    if(el && el.tagName === 'DETAILS'){ el.open = true; el.scrollIntoView(); }
  }
  window.addEventListener('hashchange', openTarget); openTarget();
})();
"""

FONTS = (
    '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500;600'
    '&family=IBM+Plex+Sans:wght@400;500;600&display=swap">'
)


def render(
    scores: dict,
    cases: list[Case],
    findings: list[Finding],
    verdicts: dict[str, Verdict],
    mining: dict | None = None,
    fragment: bool = False,
    withheld: dict[str, str] | None = None,
) -> str:
    reviewers, controls = _ordered(scores)
    payload = {
        "escape": scores["config"]["escape_cost_min"],
        "valid": scores["config"]["valid_value_min"],
        "providers": [
            {
                "name": n,
                "control": n in controls,
                "d": scores["providers"][n]["value_inputs"]["defect"],
                "c": scores["providers"][n]["value_inputs"]["control"],
            }
            for n in reviewers + controls
        ],
    }
    data = json.dumps(payload).replace("</", "<\\/")
    tool = esc(scores["run"].get("tool", "hindsight"))
    body = f"""
<div class="page">
{_header(scores)}
{_controls(scores)}
{_leaderboard(scores)}
{_rulings(scores)}
{_frontier(scores)}
{_value(scores)}
{_pairwise(scores)}
{_grid(scores, cases)}
{_dataset(scores, mining)}
{_notes(scores)}
{_details(scores, cases, findings, verdicts, withheld)}
<footer>Generated by {tool}. Seed {scores["config"]["seed"]}, {scores["config"]["bootstrap_reps"]} bootstrap
resamples. Case set sha256 <code>{esc(scores["dataset"].get("digest", "not recorded"))}</code>.
Everything on this page is recomputed from the raw comments in the run directory.</footer>
</div>
<div id="tip" hidden></div>
<script type="application/json" id="hs-data">{data}</script>
<script>{JS}</script>"""
    head = (
        "<title>Hindsight Review Benchmark</title>\n"
        '<meta name="claude:viewport-fit-sides" content="cover">\n'
        f"{FONTS}\n<style>{CSS}</style>\n"
    )
    if fragment:
        return head + body
    return (
        '<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"{head}</head><body>{body}</body></html>\n"
    )


def write_report(
    run: Run, cases: list[Case], out: Path, mining_dir: Path | None = None, fragment: bool = False
) -> None:
    scores_path = run.path / "scores.json"
    if not scores_path.exists():
        raise SystemExit("no scores.json in the run directory: run `hindsight score` first")
    scores = json.loads(scores_path.read_text())
    mining = None
    if mining_dir and (Path(mining_dir) / "MINING.json").exists():
        mining = json.loads((Path(mining_dir) / "MINING.json").read_text())
    ids = {c.id for c in cases}
    findings = [f for f in run.findings() if f.case in ids]
    Path(out).write_text(
        render(scores, cases, findings, run.resolved(), mining, fragment, run.embargoed())
    )
