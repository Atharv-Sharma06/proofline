# Design

## 1. What is at stake

An AI reviewer sits at the merge gate. It can fail in two ways, and the two are
coupled.

A **miss** lets a bug ship. A **false alarm** costs a developer a few minutes,
and then it costs more: a team that has dismissed twenty wrong comments stops
reading the twenty-first, which is the one that was right. Noise is a direct
cost and also a cause of later misses.

A benchmark decides which reviewer gets installed at that gate, across many
teams at once, and it tells every vendor what to optimise for. Its mistakes are
multiplied by adoption. The common ones:

| Mistake | What it rewards |
|---|---|
| Labels are somebody's opinion: injected bugs, a model's list of "issues", the author's taste | Agreeing with the benchmark's author |
| The reviewer can see the future: a fork that contains the fix, or a label that was in the training data | Search and memory |
| Only recall is scored | Saying more |
| Fifty pull requests, one run each, a point estimate, an unmeasured LLM as judge | Luck, and whoever the judge happens to favour |
| Published by a vendor, not reproducible by anyone else | The publisher |

That sets the bar for this design. Labels that nobody on the benchmark chose. A
reviewer that sees only what existed on the day. Noise priced next to every
catch. Uncertainty stated. Every verdict open to challenge. And a full run that
anyone can repeat for nothing, including the vendors who lose.

## 2. Pipeline

```
 upstream history
       │  mine        a later commit by the maintainers names the change that broke things
       ▼
   cases/*.json       parent(culprit) → culprit, where the bug is, when the label went public
       │  curate      what the bug is, how bad, what a comment must say to have found it, probes
       ▼
    mirror            two commits, nothing later, verified blob for blob
       │
       ├── review     local: controls, static analysis, any CLI
       └── gh replay  hosted: one organisation per provider, one repository per case and trial
       ▼
  findings/*.jsonl    every comment, normalised, raw payloads kept
       │  judge       lexical → any command → human adjudication; blind; scored on probes
       ▼
  verdicts            hit · valid · noise · unjudged, each with who ruled and why
       │  score       catch, catch@k, noise, signal in the field, net value; bootstrap; pairs
       ▼
  report.html         instrument checks first, then results, then every individual call
```

Each stage reads files and writes files. Any stage can be re-run alone, so a
contested verdict changes one line and the leaderboard is recomputed in seconds
without repeating a review.

## 3. Decisions

### 3.1 Ground truth is a maintainer's attribution

A change becomes a defect case only when a later commit, written by the
project's maintainers, names it as the cause of a regression: `Regression in
<sha>`, a `Fixes: <sha>` trailer, `introduced in #1234`. The patterns live in
`mine.DEFAULT_PATTERNS` and are deliberately narrow. "Refs" and "follow-up to"
link commits without saying one broke the other, so they are not used.

Why this and not the alternatives:

- **Injected bugs** measure whether a reviewer finds the kind of bug the
  injector thinks of. Real regressions are mostly the kind nobody thought of.
- **SZZ** (blame the lines a fix touched) guesses the culprit. Here the culprit
  is stated by the people who fixed it; blame is used only to locate the bug
  inside a change that is already known to be the culprit.
- **A model's list of issues** makes the benchmark a test of agreement with
  that model.

What it costs. Only bugs that were found, fixed and explicitly attributed are
eligible, so the set leans toward regressions with visible symptoms and toward
projects with the convention. In Django, 8.3% of the changes made to shipped
code in 2025 were later blamed this way (`cases/MINING.json`); that is a floor
on the true rate, and it is the number that grounds the prevalence assumption
in scoring.

Fixes that are reverts are skipped: a revert withdraws a change without
pointing at a defect. Fixes that blame several commits are skipped: shared
blame cannot be replayed as one pull request.

### 3.2 The fix says where the bug is

`mine.localize` reports how each location was found, strongest evidence first:

| Anchor | Meaning |
|---|---|
| `culprit-lines` | Lines the culprit added that the fix deleted or rewrote |
| `insertion-context` | Culprit-written lines around code the fix had to insert |
| `shared-file` | Same file as the fix, different lines |
| `omission` | The fix is somewhere the culprit never went |

The weaker anchors are a signal to a curator. One mined case (`django-8096b525`)
turned out to blame a commit that does not contain the lines the fix changed;
it sits in `cases/pending/` with that reason and is not scored.

### 3.3 Contamination is about the label, not the code

Public code is in every model's training data and always will be. What must not
be in it is the knowledge that this particular change is broken, and how. So
the freshness of a case is the date its **label** became public, and `mine
--since` filters on the fix date, not the culprit date. A change from 2024 whose
regression was reported in October 2026 is a fresh case for any model trained
before then.

The fix date is an upper bound on the label date, because a bug report can
precede its fix by years. One mined case closes a ticket opened long before the
fix landed; it is in `cases/pending/` for that reason. A production miner should
read the tracker and use the report date.

The dataset is meant to roll forward: mining the last six months of one
repository took eight seconds and produced 21 candidates. Old cases should be
retired on a schedule rather than defended.

### 3.4 The reviewer sees a repository with no future

Forking upstream for a replay hands the reviewer the answer key: the fix is in
the history, the regression test is in the tree on `main`. `mirror.build_mirror`
creates a fresh repository holding exactly two commits, the tree at
`parent(culprit)` and the tree at the culprit, built with git plumbing so the
blobs are upstream's blobs. `verify_mirror` then proves four things or refuses
to continue: both trees match upstream blob for blob; exactly two commits are
reachable; no upstream object id resolves; and the text a reviewer sees carries
no issue number, URL, @mention, upstream sha or benchmark vocabulary.

The pull request text is the original commit message with issue references,
links and credits removed (`mirror.scrub_message`). Issue trackers are where the
later bug reports live, and an @mention posted to GitHub would notify a real
person.

Vendor configuration files and CI definitions are stripped from both trees.
Every provider is measured at defaults, and upstream CI must not run on, or
comment on, replayed pull requests.

What it costs. History is gone, for every reviewer equally. A reviewer that
leans on blame or past pull requests is handicapped relative to production.

### 3.5 Controls are matched, and are not assumed clean

For each defect case `mine.mine_controls` picks a change of similar size from
the same repository that nothing in history blames or reverts and whose added
lines still stand untouched after 120 days. This is a matched case-control
design. It exists because most real pull requests are fine, and a benchmark
made only of broken ones cannot see what a reviewer does to a team on an
ordinary day.

A control is not proof of a clean change. Comments on controls go to
adjudication like any other unmatched comment, and the ones ruled real count in
the reviewer's favour.

### 3.6 Hosted products are measured on the surface customers use

`hindsight gh` replays cases as real pull requests (`docs/RUNBOOK.md`).

- **One organisation per provider**, with only that provider's app installed.
  Attribution needs no list of bot account names, and no reviewer sees a
  competitor's comments.
- **One repository per provider, case and trial.** Two cases from one upstream
  can be months apart; in a shared repository the later base would contain the
  earlier fix. A fresh repository per trial also means a reviewer never meets
  its own earlier review.
- **Shuffled order within each case**, so no provider is systematically
  reviewed at a quieter hour.
- **Silence is recorded as silence.** A pull request with no response is a
  different outcome from a review with no comments, and both are reported.
- Repository names carry a private salt, so a vendor cannot recognise or
  pre-compute benchmark repositories.

### 3.7 The judge is an instrument, and instruments get calibrated

Deciding whether a comment "found the bug" is where benchmarks of this kind
quietly go wrong, so the judge is layered, blind and measured.

**Layers.** `LexicalJudge` runs first: a comment is a hit when it sits on the
labelled lines and satisfies the case's rubric, or satisfies the whole rubric
anywhere. It is free, deterministic and easy to argue with. `CommandJudge`
sends a blinded prompt to any program, which may be a local model. A human
adjudication file overrules both. Every verdict records its source and reason.

**Blind.** Judges and adjudicators never see which provider wrote a comment.
Vendor markup is stripped (`judge.debrand`) and the order is shuffled.

**Measured on probes.** Each case ships comments with a known answer:
paraphrased true diagnoses that must be accepted, near-misses on the same lines
that must be rejected, the defect's own description, other defects'
descriptions transplanted onto its lines, and the parrot control's generic
alarm naming the defect's own identifiers, which must be rejected. The last
kind was added after the pilot, when the parrot was credited with a catch; it
found three rubrics that accepted it. `hindsight calibrate` scores any judge
against all of them, and the result is printed above every leaderboard.

**Measured on controls.** Four reviewers with known correct scores run through
the whole pipeline on every run:

| Control | What it posts | What it must score |
|---|---|---|
| `oracle` | The labelled defect, in the label's words | Every defect credited, zero noise |
| `silent` | Nothing | Zero and zero |
| `hunk-spam` | A generic remark on every hunk | No credit; alarm on every clean change |
| `parrot` | Each hunk's identifiers plus generic alarm | No credit |

The parrot is the cheapest attack on a judge that matches location and
vocabulary. Its leaderboard row is fixed at noise by construction; what a judge
*would* have credited it with is reported separately as the judge's measured
gameability.

**Pooled adjudication.** Unmatched comments from all providers go into one
blinded pile, identical comments merged, the practice TREC uses for retrieval
judgements. A comment ruled a real issue counts for every provider that raised
it. Until a comment is ruled on it counts as noise, and the share of unruled
comments is shown next to the number it affects.

### 3.8 Metrics

| Metric | Question it answers |
|---|---|
| Catch rate, severity-weighted, with interval | How much of what shipped would it have stopped? |
| Catch@k | And if developers read only the first k comments? |
| Noise per pull request | What does it cost to listen to? |
| Signal ratio | What share of what it says is worth reading? |
| Signal in the field | The same, when only a stated share of pull requests are defective |
| Alarm rate on clean changes | Does it stay quiet when there is nothing to say? |
| Net minutes per pull request, and break-even noise cost | Does it pay for itself, under assumptions the reader sets? |
| Caught every time / at least once | Is a catch repeatable or a coin flip? |
| Response rate, latency, cost | Did it show up, how fast, for how much? |

Three of these carry positions.

*Catch@k* treats attention as a budget. A reviewer whose correct comment is the
ninth of twelve has, for most readers, not made it.

*Signal in the field* corrects for base rates. A benchmark is mostly defective
changes; production is mostly clean ones. Precision measured on the benchmark
mix flatters every reviewer. The scorer re-weights behaviour on defect cases
and on controls to a stated prevalence (default 10%, against a measured floor
of 8.3%).

*Net value* needs prices for a developer's attention and for an escaped bug.
Those are the reader's to set, so the report exposes them as sliders, and
reports a break-even that needs only one of them: the most a noise comment may
cost before the reviewer is a net loss.

A general comment that no judge has ruled on is treated as framing, neither
signal nor noise (`score.counts_as_comment`). Most reviewers open with a
walkthrough; counting it as noise punishes a courtesy and counting it as signal
rewards padding. It can still earn a catch.

### 3.9 Statistics

With tens of cases, the honest outputs are intervals and "cannot tell these two
apart".

- 95% bootstrap intervals, resampling **cases** (trials stay with their case).
- Pairs of providers are compared on the same resampled cases; a pair is
  separated only when the interval of the difference excludes zero. An exact
  sign test on per-case outcomes, Holm-adjusted across pairs, is shown beside it.
- The report states the resolution of the dataset. With 19 defect cases a catch
  rate near 50% has a half-width of about 21 points.
- Reviewers are stochastic. Each case is run several times and both "caught
  every time" and "caught at least once" are reported.

### 3.10 What a published result must carry

`validate --strict` passes; the four controls land in range; judge probe
accuracy is shown; every hit from a reviewer under test has been adjudicated;
the unruled share is shown; label dates are shown; the run directory is
published with raw payloads; the seed is stated.

### 3.11 When the publisher is also a contestant

This benchmark is built for Proofline, which sells a code reviewer. A vendor
grading itself is the weakest position a benchmark can be published from, and
readers are right to discount it. Everything above already removes the
publisher's discretion where it can be removed: maintainers choose the labels,
judges are blind to provider names, controls check the instrument, and raw data
is published. What is left are the decisions a publisher could still make after
seeing the results, and the knowledge its own product team could pick up
beforehand. These rules close both.

- **Announce the case set before running.** `hindsight validate --strict`
  prints a sha256 over every case, label, rubric and probe, and the report
  prints it again in its footer. Publish the digest and the scoring settings
  before any provider is run. Any later edit changes the digest.
- **Changes after the run are logged and scored both ways.** The pilot shows
  this is needed: one label was corrected after a reviewer comment exposed it.
  A correction like that is legitimate, but the result under the label as
  published must be released alongside the corrected one.
- **Decide before the run that it will be published.** A vendor that publishes
  only the runs it wins has selected its result. The run is released whoever
  comes first, Proofline included.
- **Proofline gets no special treatment.** The same free-tier install in its
  own organisation, at defaults, with the live release recorded. A Proofline
  config file is stripped from mirrors like any other vendor's
  (`mirror.DEFAULT_STRIP`).
- **Keep the product team away from the held-back cases.** Anyone who has seen
  a case, its rubric or its adjudications can tune a reviewer to it, without
  meaning to. That turns the case into training data. The people who build
  Proofline's reviewer see only the published slice; a held-back slice, mined
  the same way, is scored but never shown to them and is rotated every quarter.
- **Rulings from outside.** Adjudication is blind to provider names, but at
  least one adjudicator should not work at Proofline, and their rulings are
  marked as theirs in `adjudication.jsonl`.
- **The judge must not share a model family with any contestant.** A model
  judge tends to prefer text written like its own. If Proofline's reviewer is
  built on a given model family, a judge layer from that family is not used;
  every judge's probe accuracy is printed whatever family it is.
- **Competitors can rerun it.** The harness, cases and raw comments are public,
  and a contested verdict is one line in the adjudication file. A vendor that
  disagrees with its score can show why.

### 3.12 Labels are tested, not only read

A maintainer's attribution says which change broke something; a curator's
summary says what broke. Both can be wrong, and the pilot found a wrong
summary. `hindsight check-labels` tests every label with the project's own
evidence: the regression test the fix added.

- The tests a fix added or changed are found from its diff: every test function
  that contains an added line, decorators included.
- They run on three trees: the fix (must pass), the change under review (must
  fail) and its parent (must pass). On the two older trees the tests are
  transplanted into that tree's own test file, together with any helpers the fix
  added beside them, with missing imports added under a guard. Copying the
  fix's whole test file fails too often, because it imports names that did not
  exist yet; it is the fallback.
- A run records each test's status on each tree and the exception chain of the
  failure, so a curator can compare what the test saw with what the label says.

Outcomes are reported, never forced into "pass": `confirmed`; `different-failure`
(the parent fails too, but differently, typically because the test also covers
behaviour the change added); `fails-before` (same failure on both, so the test
cannot isolate the change); `skipped` (for example, the test needs PostgreSQL);
`not-reproduced` (the label is in doubt). Each non-confirmation carries a
curator's note in its case file. For the seed: 14 confirmed, 4
different-failure, 1 fails-before, 2 skipped, none not-reproduced.

### 3.13 Security findings

A benchmark that collects review comments on real code will sometimes collect
an unreported vulnerability. The pilot did: one comment showed that a Django
security fix does not hold on Python 3.12 builds lacking a CPython patch. Such a
comment is ruled on like any other, because a reviewer that finds a
vulnerability deserves the credit, but publishing its text would be publishing
an exploit recipe.

An adjudicator marks the ruling with `"embargo": "<reason>"`. `hindsight redact`
then replaces the comment's text and the ruling's note with a placeholder
holding a sha256 of the original, so that when the embargo ends the published
text can be shown to be the text that was ruled on. Finding ids, rulings and
scores are unchanged, and the report shows the placeholder. The project's
security team is told before the run is published.

## 4. Threats to validity

| Threat | Mechanism | What remains |
|---|---|---|
| Labels reflect the benchmark author's taste | Maintainer attribution; the quoted sentence is stored in each case; the fix's own test is run on the change and its parent (§3.12) | Rubrics and severities are still one curator's reading of the fix |
| The reviewer reads the answer | Two-commit mirror with verification; scrubbed text | A web-enabled reviewer can still search for the code itself |
| The label was in training data | Filter on label date; rolling window | Fix date is only an upper bound on report date |
| Real issues outside the labels are scored as noise | Pooled blind adjudication; unruled share shown | Adjudicator error; one adjudicator in the seed run |
| The judge favours a style or a vendor | Blind judging; probes; controls | Probes are written by the case's curator |
| Keyword-matching judge is gamed | Parrot control measures it; adjudication of hits required before publishing | The lexical judge alone is not publishable |
| Volume is rewarded | Noise per PR, catch@k, field signal, net value | Comment granularity differs between products; a multi-issue comment counts once |
| Clean changes are not clean | Controls matched and aged; comments on them adjudicated | Latent bugs not yet found |
| Too few cases to rank | Intervals, paired tests, stated resolution | The seed is one repository and one language |
| A vendor tunes to the benchmark | Salted repository names; rolling labels; raw data public | A public benchmark is a target; hold back a slice |
| The publisher, Proofline, competes | Case-set digest published first; publish whatever the result; same install as everyone; held-back slice kept from its product team; outside adjudicator (§3.11) | Readers must trust that the held-back slice stayed held back |
| Products change without notice | Runs are dated snapshots with raw payloads | Longitudinal runs are needed to notice |
| Publishing a reviewer's comment discloses a vulnerability | Embargo and redaction; the project is told first (§3.13) | Depends on the adjudicator recognising it |
| Selection: only attributed regressions | Stated; mining report lists what was skipped and why | Subtle bugs nobody traced are absent |

## 5. What the first run changed

The pilot (`runs/pilot/`, summarised in the README) was run to test the
instrument, and it found faults in it. Each one changed the design.

- **Adjudication is part of the measurement.** The automatic judge's first pass
  read 55% and 42% for the two agent reviewers; the adjudicated figures are 46%
  and 35%. The report carries a table of what rulings changed.
- **A label was wrong, and a reviewer comment exposed it.** The curator had
  inferred a failure from the shape of the fix; the upstream regression test
  showed a different one. That is why labels are now tested (§3.12).
- **A control caught a weak rubric, and the fix was general.** The parrot was
  credited with a catch. Rather than patch the one rubric, the parrot's text
  became a calibration probe run against every rubric; it found two more.
- **"Real but not labelled" needs a standard of proof.** A comment outside the
  labels is ruled real only once its claim has been reproduced by running the
  project just before and just after the change (in a browser, for JavaScript).
  Of the comments tried, two rested on a false account of the old behaviour and
  were ruled down; 30 pooled comments, describing 18 distinct problems, held up.
- **Controls are not clean.** Nine of those problems were in six of the 21
  unblamed control changes. Counted as false alarms, they would have put one
  reviewer's alarm rate on clean changes at 24% instead of 2%. §3.5 assumed
  this could happen; the pilot measured it.
- **A comment found a security problem**, which is why §3.13 exists.
- **A stale control is caught.** After a label was corrected, the oracle
  control dropped to 94% until it was re-run, because it was still posting the
  old description. That is the check doing its job.
- **A local agent cannot be blinded by instruction.** The pilot reviewers had a
  shell and used it to run code. Blinding was established afterwards by
  auditing every transcript (`tools/audit_cli_sessions.py`). Hosted products do
  not have this problem; they only ever see the mirror.
- **Shared model families.** The assistant that helped write the rubrics and
  both pilot reviewers are from one family, so rubric vocabulary may favour
  them. Every credited catch was ruled on by hand for that reason, and a second
  curator from outside that family should write half of every rubric set before
  hosted results are published.

## 6. What is deliberately left out

- **No composite "score".** One number invites tuning to it. The report sorts
  by net value because something has to come first, and then lets the reader
  move the assumptions.
- **No credit for style, tests or documentation comments**, and no penalty
  beyond their reading cost. Whether a team wants those is a preference; whether
  a shipped bug was caught is not.
- **No judge that cannot be audited.** A hosted LLM can be a judge layer, but
  its verdicts sit in a file next to its measured probe accuracy.

## 7. Next

1. Run the hosted providers (`docs/RUNBOOK.md`). The harness is implemented and
   tested against a fake API; it has not opened a real pull request.
2. Run the two label checks that need PostgreSQL, and report the withheld
   security finding to Django before publishing the pilot run.
3. More repositories and languages. `Fixes:` trailers and `(#1234)` references
   are already resolved by the miner.
4. A second curator on every rubric, with agreement reported.
5. Report date from the issue tracker instead of fix date.
6. A held-back slice that is never published or shown to Proofline's product
   team, rotated quarterly.
7. Splitting multi-issue comments before judging.
