# Hindsight

A code review benchmark built from bugs that shipped.

Every case replays a real change that the project's own maintainers later named
as the cause of a regression. The reviewer under test sees the repository as it
was that day and nothing after. It is scored on two things: whether it says
what the fix later proved, and how much else it makes a developer read.

```
mine → curate → mirror → review → judge → score → report
```

Built for Proofline, which also offers a code reviewer and so competes in
this benchmark. The benchmark is called Hindsight, not Proofline, on purpose:
a result a vendor publishes about itself is only worth reading if the vendor
cannot steer it. [docs/DESIGN.md §3.11](docs/DESIGN.md) lists the rules
that keep Proofline from steering it, and Proofline is the first provider in
`providers.example.json`, set up the same way as every other provider.

Standard library only. `pip install -e .`, or run `python -m hindsight` from a
checkout. Python 3.11+ and git.

## Why it is built this way

A review bot sits at the merge gate. A miss ships a bug. A false alarm costs a
few minutes and then teaches the team to stop reading, which turns the next
correct comment into a miss. A benchmark that scores only recall picks the
loudest reviewer; one whose labels are opinions picks the reviewer that agrees
with its author; one that forks the upstream repository lets the reviewer read
the fix.

| Risk | What Hindsight does | Where |
|---|---|---|
| Labels are opinions | A case exists only if maintainers wrote "regression in `<sha>`" in a later commit | `hindsight/mine.py` |
| Labels are wrong | Each fix's own regression test is run on the fix, the change and the change's parent | `hindsight check-labels` |
| The reviewer sees the future | Two-commit mirror, verified blob for blob, text scrubbed of issue links | `hindsight/mirror.py` |
| The label was in training data | Cases are selected by the date the *label* went public | `mine --since` |
| Recall rewards noise | Noise per PR, catch@k, alarm rate on matched clean changes, signal re-weighted to real-world prevalence | `hindsight/score.py` |
| The judge is biased or gameable | Blind, layered judges, each scored on probes; four control reviewers with known answers on every run | `hindsight/judge.py`, `hindsight/reviewers.py` |
| Real issues outside the labels count as noise | Pooled, blind adjudication; a claim is ruled real only once reproduced; unruled share is shown | `hindsight queue`, `hindsight adjudicate` |
| A comment reveals an unfixed vulnerability | Ruled like any other, text withheld from everything published until the project is told | `hindsight redact` |
| Small samples crown winners | Bootstrap intervals over cases, paired comparisons, stated resolution | `hindsight/stats.py` |
| Nobody can check it | Every verdict stored with who ruled and why; re-scoring takes seconds | `runs/<name>/` |
| The publisher competes | A digest of the case set is published before any run; the run is published whatever it shows | `hindsight validate`, DESIGN §3.11 |

The reasoning, the trade-offs and the remaining weaknesses are in
[docs/DESIGN.md](docs/DESIGN.md).

## What is in the box

**A seed dataset** (`cases/`): 19 regressions from Django, mined from fixes
committed between June and November 2026, with 21 defects between them, plus 21
matched changes that nobody has blamed. Each defect case links the upstream fix
and quotes the sentence that attributes it. Every label has been tested by
running the fix's own regression test (see below). Two more mined cases are in
`cases/pending/` with the reason they are not scored.

**A pilot run** (`runs/pilot/`): the four controls, `ruff` as a static-analysis
baseline, and two command-line reviewers, with every comment ruled on. Open
`runs/pilot/report.html`.

**The hosted harness** (`hindsight gh`): replays cases as real pull requests,
one organisation per provider, and collects what each product says. See
[docs/RUNBOOK.md](docs/RUNBOOK.md).

## The labels hold up

`hindsight check-labels` takes the regression test each upstream fix added and
runs it three times: on the fix (it must pass), on the change under review with
the test transplanted in (it must fail), and on that change's parent (it must
pass). For the 21 seed labels:

| Outcome | Labels | Meaning |
|---|---|---|
| confirmed | 14 | Fails on the change, passes on its parent and on the fix |
| different failure | 4 | Also fails on the parent, for lack of behaviour the change itself added; on the change it fails exactly as the label says |
| fails before | 1 | The test uses a model field added after the change, so it cannot run on that tree |
| skipped | 2 | The tests need PostgreSQL; one was reproduced by hand on SQLite instead |

No label failed the check. The one label that adjudication found to be wrong
(see below) was written before this check existed. For that case the check
reports a different failure from the one the first version of the label
described, so it would have flagged the label for a second look.

## Pilot results

Run of 2026-12-01, in `runs/pilot/`. The reviewers under test are local
command-line runs, not hosted review products: `ruff` on the added lines, and
headless Claude Code sessions on Haiku 5.5 (two trials) and Sonnet 5.5 (one
trial) with the prompt in `tools/review_prompt.md`.

| Reviewer | Catch rate (95% interval) | Noise / PR | Signal | Alarm on clean PRs | Defects found | Cost / review |
|---|---|---|---|---|---|---|
| `claude-cli-haiku` | 46% (30 to 64) | 0.07 | 89% | 2% | 8 every run, 14 in at least one, of 21 | $0.012 |
| `claude-cli-sonnet` | 35% (16 to 60) | 0 | 100% | 0% | 9 of 21 | $0.094 |
| `ruff` | 0% | 0.12 | 0% | 5% | 0 of 21 | free |
| control `oracle` | 100% | 0 | 100% | 0% | 21 of 21 | |
| control `silent` | 0% | 0 | | 0% | 0 | |
| control `parrot` | 0% | 3.7 | 0% | 100% | 0 | |
| control `hunk-spam` | 0% | 7.1 | 0% | 100% | 0 | |

Every comment from a reviewer under test has a ruling, except one that concerns
Oracle only. A comment outside the labels was ruled a real issue only after its
claim was reproduced by running Django just before and just after the change.

What the run showed:

1. **The instrument behaves.** All four controls land where they must. Static
   analysis found none of the 21 shipped regressions; two agent reviewers found
   between a third and a half of them.
2. **It declines to rank the two reviewers.** Haiku is 11 points ahead on catch
   rate with an interval of −14 to +33, and 5.7 minutes per pull request ahead
   on net value with an interval of −3.6 to +15. With 19 cases, gaps under about
   21 points cannot be resolved, and the report says so instead of naming a
   winner.
3. **One run is not a measurement.** Of the 14 defects Haiku found, 6 were found
   in only one of its two runs.
4. **The automatic judge was optimistic, and the controls said so.** Its first
   pass read 55% and 42%; after rulings the figures are 46% and 35%. One label
   was wrong (a reviewer described the real upstream failure where the curator
   had described a neighbouring one), one was too broad, and three credited
   comments were about something else. The parrot control was credited with a
   catch for restating code with alarming words. That led to a calibration probe
   that tries the parrot's text against every rubric; it found three weak
   rubrics, which are now fixed.
5. **Unblamed is not the same as clean.** Reviewers found nine regressions in
   six of the 21 control changes, each reproduced before and after the change.
   Among them: the admin date picker opens 400 px from its link in
   right-to-left layouts; `inspectdb` now writes models that fail Django's own
   checks; async signals raise when an unrelated context variable holds a numpy
   array. Scored as false alarms, these would have put Haiku's alarm rate on
   clean changes at 24%. Ruled on, it is 2%.
6. **Upstream attributions are a subset of the truth.** On the defect cases, a
   further nine reproducible problems sit outside the labels; one change carries
   three of them.
7. **Five defects were caught by nobody**: a new mutable attribute that
   `clone()` does not copy, PostgreSQL's position rule for `DISTINCT ON`, an
   exception that became reachable from a client's `Accept` header, a form
   field whose `to_python()` does not validate, and default ordering applied to
   a union over a related field. Each needs knowledge of code the diff does not
   show.
8. **A review comment found a security problem.** It shows that a Django
   security fix does not hold on Python 3.12 builds lacking a CPython patch. It
   is ruled valid and counted, and its text is withheld from this repository
   until Django's security team has been told (`hindsight redact`).

The pilot cost $4.72 for 120 reviews; a hosted run on free tiers costs nothing.
Both pilot reviewers share a model family with the assistant that helped write
the rubrics, which is why every credited catch was ruled on by hand.

## Is it fast?

Measured on a 4-core machine from a fresh clone of this repository:

| Step | Time |
|---|---|
| Test suite (41 tests) | 2.5 s |
| First `review` with the controls and `ruff`: clones Django, builds and verifies 40 mirrors | 95 s |
| The same, once mirrors exist (each is re-verified, never trusted) | 8 s |
| `judge`, `score` (2,000 bootstrap resamples), `report` | under 1 s each |
| `check-labels` on 21 labels (63 Django test runs) | 4.5 min |

Mirrors are built four at a time (31 s for 40, against 68 s one at a time).
Each takes 86 MB on disk, of which 12 MB is the git pack a GitHub replay pushes.
The slow parts are deliberate: every mirror is checked blob for blob against
upstream, and every label check runs the real test suite three times.

## Try it

Everything below runs offline once the upstream clone exists.

```bash
python -m hindsight validate --strict
```

```bash
python -m hindsight calibrate
```

```bash
python -m hindsight review --run runs/mine --jobs 4 --reviewer oracle --reviewer silent --reviewer hunk-spam --reviewer parrot --reviewer ruff
```

```bash
python -m hindsight judge --run runs/mine
```

```bash
python -m hindsight score --run runs/mine
```

```bash
python -m hindsight report --run runs/mine
```

The first `review` clones Django into `work/upstream/` (370 MB) and builds one
verified mirror per case under `work/mirrors/`; see "Is it fast?" for timings.

### Check the labels

The label check runs Django's own test suite, so it needs Django's test
dependencies in some interpreter:

```bash
python -m venv work/venv-django
```

```bash
work/venv-django/bin/pip install asgiref sqlparse pyyaml tblib
```

```bash
python -m hindsight check-labels --python work/venv-django/bin/python --jobs 4 --write
```

`--runner-arg=--settings=<module>` passes settings through to Django's runner,
for the two labels that need PostgreSQL.

### Benchmark your own reviewer

Any command that prints findings as JSON can be benchmarked:

```bash
python -m hindsight review --run runs/mine --trials 3 --jobs 4 --reviewer 'cmd:my-reviewer=/path/to/review.sh'
```

The command runs in a checkout of the pull request's head. `HINDSIGHT_BASE`,
`HINDSIGHT_HEAD`, `HINDSIGHT_TITLE`, `HINDSIGHT_BODY_FILE` and
`HINDSIGHT_DIFF_FILE` describe the change. It prints
`[{"path": ..., "line": ..., "body": ...}]`. `tools/claude_cli_reviewer.py` is a
worked example.

### Mine another repository

```bash
python -m hindsight mine --repo ~/src/some-project --url https://github.com/org/some-project --since 2026-07-01 --controls --out cases-new
```

Mined cases know that a change was blamed and which lines the fix touched. A
curator then writes what the bug is, how severe, the rubric and the probes
(`tools/seed_curation.py` shows the seed's). `validate --strict` refuses a case
without them.

### Rule on a verdict

```bash
python -m hindsight queue --run runs/mine --out queue.jsonl --include unjudged hit
```

Fill in `label` and `by` for the rows you rule on, then:

```bash
python -m hindsight adjudicate --run runs/mine queue.jsonl
```

A ruling may carry `"embargo": "<reason>"`. Before publishing a run, replace the
text of withheld comments (their ids, rulings and scores stay):

```bash
python -m hindsight redact --run runs/mine
```

## Layout

```
hindsight/
  mine.py        attribution mining, defect localisation, matched controls
  mirror.py      the two-commit repository a reviewer sees, and its verification
  verify.py      label checks: the fix's regression test on fix, change and parent
  reviewers.py   controls, ruff, cmd: and file: adapters
  github.py      replay as real pull requests; collect and normalise comments
  judge.py       lexical judge, command judge, probes, layering, adjudication
  score.py       metrics, prevalence re-weighting, bootstrap, pairwise, control checks
  stats.py       intervals, sign test, Holm
  report.py      the HTML report
  run.py         run directory: findings, rulings, scoring, redaction, review loop
cases/           seed dataset, MINING.json, pending/
runs/pilot/      findings, verdicts, adjudication, scores, report
tools/           seed curation, example CLI reviewer and its prompt, session audit
tests/           41 tests on a synthetic upstream with one known regression
docs/            DESIGN.md, RUNBOOK.md
.github/         CI: ruff, the tests, strict validation and judge calibration on 3.11 to 3.13
```

## Limits, stated plainly

- One repository, one language, 19 cases. The intervals are wide and the report
  says how wide.
- No hosted review product has been run yet. The harness is tested against a
  fake API only.
- Rubrics, severities and probes were written by one curator, and the pilot was
  ruled on by one adjudicator. A second of each, with agreement reported, is the
  next step.
- Three labels rest on reading rather than a test that isolates the change: two
  need PostgreSQL, and one test cannot run on the older tree.
- The lexical judge alone is not enough to publish: hits must be ruled on.
- The fix date is an upper bound on when a bug became public knowledge.
