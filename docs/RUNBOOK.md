# Running the hosted providers for $0

This is the run the benchmark is built for: each provider's GitHub App reviews
real pull requests at default settings, on its free tier. The harness
(`hindsight gh`) is implemented and tested against a fake GitHub API. It has not
yet been pointed at the real one; expect to fix small things on first contact.

## What it costs

Money: nothing. Free organisations, public repositories, free review tiers.

Time: about ten minutes of clicking per provider, then waiting. With 19 defect
cases, 21 controls and 3 trials, each provider reviews 120 pull requests. At the
default pace of 30 per hour that is four hours per provider, run in parallel.

## Proofline is a contestant

Proofline runs this benchmark and also competes in it. Set Proofline up first,
in exactly the way the other providers are set up below: its own organisation,
installed from the public listing, on the free plan, at default settings. Do
not use an internal build, a staff account, a raised limit or a tuned
configuration. A Proofline config file in the mirrored repository is stripped
like any other vendor's.

Before opening the first pull request, do the steps in DESIGN.md §3.11: publish
the case-set digest that `hindsight validate --strict` prints, and agree to
publish the run whatever it shows.

## Setup, once per provider

1. **Create a free GitHub organisation** for the provider, for example
   `hs-<random>-a`. One organisation per provider is what keeps reviewers from
   seeing each other and makes attribution unambiguous.
2. **Install that provider's GitHub App** on the organisation with access to
   *all repositories*, so repositories created later are covered. Choose the
   free plan. Change no settings: the benchmark measures defaults.
3. **Install nothing else** there. No other review bot, no CI app.
4. Add the provider to `providers.json` (start from `providers.example.json`).
   Record the install date and plan in `notes`; it is printed in the report.

Set `salt` to a private random string. Repository names are derived from it, so
nobody can recognise or pre-compute the benchmark's repositories without it.

`gh auth status` must show an account that can create repositories in every
organisation (`repo` scope; `delete_repo` is not needed).

## Run

```bash
hindsight gh plan --config providers.json --run runs/2026-12
```

Lists every pull request that will be opened. Read it before continuing.

```bash
hindsight gh replay --config providers.json --run runs/2026-12 --limit 4
```

Opens the first four as a smoke test. Check on GitHub that each provider
responded. Some products need the first review requested by hand, or only
review on request; set `trigger` for those.

```bash
hindsight gh replay --config providers.json --run runs/2026-12 --per-hour 30
```

Opens the rest. Safe to interrupt and re-run: state lives in
`runs/2026-12/github/state.json` and nothing is opened twice.

Wait at least an hour after the last pull request opens, then:

```bash
hindsight gh collect --config providers.json --run runs/2026-12
```

Fetches inline comments, review bodies and issue comments, stores the raw
payloads under `github/raw/`, and writes normalised findings. A pull request
with no response is recorded as `no_response`, not as a clean review.

```bash
hindsight judge --run runs/2026-12
```

```bash
hindsight queue --run runs/2026-12 --out queue.jsonl --include unjudged hit
```

The queue is pooled and blind: no provider names, identical comments merged,
order shuffled. Rule on each row (`hit`, `valid` or `noise`, plus `by`). Rule on
the automatic hits too; the parrot control shows why.

```bash
hindsight adjudicate --run runs/2026-12 queue.jsonl
```

```bash
hindsight score --run runs/2026-12
```

```bash
hindsight report --run runs/2026-12
```

```bash
hindsight gh archive --config providers.json --run runs/2026-12
```

## Before publishing

- `hindsight check-labels` has been run on the case set, and every result that
  is not `confirmed` has a curator's note.
- Any ruling marked with an embargo has been reported to the project, and
  `hindsight redact` has been run on the run directory.

- The four controls are in range (`hindsight review --reviewer oracle
  --reviewer silent --reviewer hunk-spam --reviewer parrot` into the same run).
- Every hit from a reviewer under test has an adjudicated verdict.
- The report shows label dates, judge probe accuracy and the unruled share.
- The run directory is published alongside the report, raw payloads included.
- The case-set digest in the report footer matches the one published before
  the run. If a label was corrected afterwards, keep a copy of the published
  case set, score the run against it as well (`--cases`), and publish both.
- At least one person who ruled on comments does not work at Proofline.

## Being a good guest

- Free tiers have rate limits. Keep `--per-hour` modest and expect to spread a
  run over a day. A rate-limited pull request shows up as `no_response`; re-open
  it rather than scoring it as a miss.
- Mirrors are snapshots of open-source code and keep the upstream licence file.
  Archive them when the run is collected.
- The replayed pull request text has @mentions, issue numbers and links
  removed, so nothing pings upstream maintainers or their tracker.
- Read each provider's terms. Evaluation is what a free tier is for, but
  automated use may have limits.
- Record the date. Hosted reviewers change without notice; a result is a
  snapshot.
