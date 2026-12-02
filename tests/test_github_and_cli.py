import json
import sys

import pytest

from hindsight import github
from hindsight.cli import main
from hindsight.model import save_case
from hindsight.reviewers import (
    Command,
    FromFiles,
    extract_json,
    make_reviewer,
    parse_comments,
    pull_request,
)
from hindsight.run import Mirrors, Run

from .conftest import URL


class FakeGitHub:
    """Records every call; answers like the REST API does."""

    def __init__(self, payloads=None):
        self.calls, self.pushes, self.payloads = [], [], payloads or {}

    def api(self, method, path, fields=None, paginate=False):
        self.calls.append((method, path, fields))
        if method == "POST" and path.endswith("/pulls"):
            return {
                "number": 1,
                "html_url": f"https://github.com{path}/1",
                "created_at": "2026-01-01T00:00:00Z",
            }
        if method == "GET":
            for suffix, payload in self.payloads.items():
                if path.endswith(suffix):
                    return payload
            return (
                [] if paginate else {"created_at": "2026-01-01T00:00:00Z", "user": {"login": "me"}}
            )
        return {}

    def push(self, mirror, owner, repo):
        self.pushes.append((owner, repo, mirror.head_branch))


def config(**kw):
    return github.ReplayConfig(
        providers=[
            github.Provider("acme", "hs-acme"),
            github.Provider("bolt", "hs-bolt", trigger="@bolt review"),
        ],
        salt="s3cret",
        **kw,
    )


def test_plan_isolates_every_provider_case_and_trial(defect_case):
    steps = github.plan([defect_case], config(trials=2))
    assert len(steps) == 4
    assert len({(s["owner"], s["repo"]) for s in steps}) == 4  # one repository each
    assert all(defect_case.head_sha[:6] not in s["repo"] for s in steps)  # names reveal nothing
    assert github.plan([defect_case], config(trials=2)) == steps  # and are reproducible
    other_salt = github.ReplayConfig(providers=config().providers, salt="different")
    assert {s["repo"] for s in github.plan([defect_case], other_salt)}.isdisjoint(
        {s["repo"] for s in steps}
    )


def test_replay_opens_scrubbed_pull_requests_and_resumes(upstream, defect_case, tmp_path):
    run, gh = Run(tmp_path / "run"), FakeGitHub()
    mirrors = Mirrors(upstream.path.parent, tmp_path / "mirrors", "s3cret")
    github.replay(run, [defect_case], config(), mirrors, gh=gh, per_hour=0, log=lambda _: None)
    opened = [c for c in gh.calls if c[1].endswith("/pulls")]
    assert len(opened) == 2 and len(gh.pushes) == 2
    for _method, _path, fields in opened:
        assert fields["title"] == "Added discounts to cart totals." and fields["base"] == "main"
        assert "@" not in fields["body"] and "#" not in fields["body"]
    assert any(
        c[2] == {"body": "@bolt review"} for c in gh.calls
    )  # only where a trigger is configured
    created = [c for c in gh.calls if c[1].endswith("/repos")]
    assert {c[1] for c in created} == {"/orgs/hs-acme/repos", "/orgs/hs-bolt/repos"}
    assert all(c[2]["private"] is False and c[2]["has_issues"] is False for c in created)
    before = len(gh.calls)
    github.replay(run, [defect_case], config(), mirrors, gh=gh, per_hour=0, log=lambda _: None)
    assert len(gh.calls) == before  # nothing is opened twice


def test_dry_run_touches_nothing(upstream, defect_case, tmp_path):
    gh, lines = FakeGitHub(), []
    github.replay(
        Run(tmp_path / "run"),
        [defect_case],
        config(),
        Mirrors(upstream.path.parent, tmp_path / "m"),
        gh=gh,
        dry_run=True,
        log=lines.append,
    )
    assert not gh.calls and not gh.pushes and sum("would open" in x for x in lines) == 2


BOT = {"login": "acme-review[bot]", "type": "Bot"}
ME = {"login": "me", "type": "User"}


def test_normalise_orders_filters_and_times_comments():
    provider = github.Provider("acme", "hs-acme")
    inline = [
        {
            "id": 12,
            "user": BOT,
            "body": "second",
            "path": "a.py",
            "line": 9,
            "side": "RIGHT",
            "created_at": "2026-01-01T00:03:00Z",
        },
        {
            "id": 11,
            "user": BOT,
            "body": "first",
            "path": "a.py",
            "line": 4,
            "side": "RIGHT",
            "created_at": "2026-01-01T00:02:00Z",
        },
        {
            "id": 13,
            "user": BOT,
            "body": "a reply",
            "path": "a.py",
            "line": 4,
            "in_reply_to_id": 11,
            "created_at": "2026-01-01T00:04:00Z",
        },
        {
            "id": 14,
            "user": BOT,
            "body": "on a deleted line",
            "path": "a.py",
            "line": 3,
            "side": "LEFT",
            "created_at": "2026-01-01T00:05:00Z",
        },
        {
            "id": 15,
            "user": ME,
            "body": "author talking",
            "path": "a.py",
            "line": 1,
            "created_at": "2026-01-01T00:06:00Z",
        },
    ]
    reviews = [
        {
            "id": 20,
            "user": BOT,
            "body": "## Summary\nLooks risky.",
            "state": "COMMENTED",
            "submitted_at": "2026-01-01T00:01:30Z",
        },
        {
            "id": 21,
            "user": BOT,
            "body": "",
            "state": "APPROVED",
            "submitted_at": "2026-01-01T00:07:00Z",
        },
    ]
    issue = [
        {
            "id": 30,
            "user": {"login": "github-actions[bot]"},
            "body": "CI failed",
            "created_at": "2026-01-01T00:00:10Z",
        }
    ]
    findings, review = github.normalise(
        provider, "c1", 0, "2026-01-01T00:00:00Z", "me", inline, reviews, issue
    )
    assert [(f.kind, f.body.splitlines()[0], f.line) for f in findings] == [
        ("summary", "## Summary", None),
        ("inline", "first", 4),
        ("inline", "second", 9),
        ("inline", "on a deleted line", None),
    ]
    assert [f.order for f in findings] == [0, 1, 2, 3]
    assert (review.status, review.latency_s, review.n_findings) == ("reviewed", 90.0, 4)


def test_silence_is_recorded_as_silence_not_as_a_clean_review():
    provider = github.Provider("acme", "hs-acme", bots=["acme-review[bot]"])
    stranger = [
        {
            "id": 1,
            "user": {"login": "someone-else[bot]"},
            "body": "hi",
            "created_at": "2026-01-01T00:01:00Z",
        }
    ]
    findings, review = github.normalise(
        provider, "c1", 0, "2026-01-01T00:00:00Z", "me", [], [], stranger
    )
    assert findings == [] and review.status == "no_response" and review.latency_s is None
    approved = [
        {
            "id": 2,
            "user": BOT,
            "body": "",
            "state": "APPROVED",
            "submitted_at": "2026-01-01T00:02:00Z",
        }
    ]
    findings, review = github.normalise(
        provider, "c1", 0, "2026-01-01T00:00:00Z", "me", [], approved, []
    )
    assert findings == [] and review.status == "reviewed" and review.latency_s == 120.0


def test_collect_keeps_raw_payloads(upstream, defect_case, tmp_path):
    run = Run(tmp_path / "run")
    mirrors = Mirrors(upstream.path.parent, tmp_path / "mirrors", "s3cret")
    github.replay(
        run, [defect_case], config(), mirrors, gh=FakeGitHub(), per_hour=0, log=lambda _: None
    )
    gh = FakeGitHub(
        {
            "/pulls/1/comments": [
                {
                    "id": 1,
                    "user": BOT,
                    "body": "off-by-one in page offset",
                    "path": "shop/cart.py",
                    "line": 7,
                    "side": "RIGHT",
                    "created_at": "2026-01-01T00:02:00Z",
                }
            ]
        }
    )
    github.collect(run, config(), gh=gh, log=lambda _: None)
    assert {f.provider for f in run.findings()} == {"acme", "bolt"}
    assert run.meta()["providers"]["acme"]["kind"] == "product"
    raw = json.loads(
        (run.path / "github" / "raw" / "acme" / f"{defect_case.id}-0.json").read_text()
    )
    assert raw["inline"][0]["body"] == "off-by-one in page offset"


# --------------------------------------------------------------- reviewers


def test_reviewer_output_parsing_is_forgiving_about_wrapping():
    assert extract_json(
        'Here you go:\n```json\n[{"path": "a.py", "line": 3, "body": "x"}]\n```'
    ) == [{"path": "a.py", "line": 3, "body": "x"}]
    comments = parse_comments(
        {
            "summary": "Overall fine.",
            "findings": [
                {"file": "a.py", "line": "12", "message": "bug"},
                {"body": ""},
                {"body": "general remark"},
            ],
            "meta": {"cost_usd": 0.01},
        }
    )
    assert [(c.kind, c.path, c.line) for c in comments] == [
        ("summary", None, None),
        ("inline", "a.py", 12),
        ("summary", None, None),
    ]
    assert comments.meta == {"cost_usd": 0.01}
    with pytest.raises(ValueError):
        make_reviewer("nonsense")


def test_blind_reviewers_never_receive_the_answer_key(upstream, defect_case, tmp_path):
    mirrors = Mirrors(upstream.path.parent, tmp_path / "mirrors")
    pr = pull_request(defect_case, mirrors.get(defect_case))
    assert (
        defect_case.id not in pr.id
        and defect_case.head_sha[:7] not in f"{pr.id}{pr.title}{pr.body}{pr.head}"
    )
    script = tmp_path / "rev.py"
    script.write_text(
        "import json, os, subprocess\n"
        "diff = open(os.environ['HINDSIGHT_DIFF_FILE']).read()\n"
        "assert subprocess.run(['git', 'cat-file', '-e', os.environ['HINDSIGHT_HEAD']]).returncode == 0\n"
        "print(json.dumps([{'path': 'shop/cart.py', 'line': 7, 'body': 'seen ' + os.environ['HINDSIGHT_TITLE']}] if 'number * size' in diff else []))\n"
    )
    comments = Command(f"{sys.executable} {script}", "stub").review(pr)
    assert comments[0].body == "seen Added discounts to cart totals."
    with pytest.raises(RuntimeError):
        Command("exit 2").review(pr)
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / f"{pr.id}.json").write_text(
        '{"findings": [{"path": "shop/cart.py", "line": 7, "body": "b"}]}'
    )
    assert FromFiles(str(tmp_path / "out"), "ext").review(pr)[0].line == 7


# --------------------------------------------------------------------- CLI


def test_pipeline_end_to_end(upstream, defect_case, tmp_path, capsys):
    cases, run, work = tmp_path / "cases", tmp_path / "run", tmp_path / "work"
    assert (
        main(
            [
                "mine",
                "--repo",
                str(upstream.path),
                "--url",
                URL,
                "--since",
                "2025-05-01",
                "--out",
                str(cases),
                "--controls",
                "--controls-since",
                "2025-01-02",
                "--rate-window",
                "2025-01-15",
                "2025-03-01",
            ]
        )
        == 0
    )
    assert len(list(cases.glob("shop-*.json"))) == 2 and (cases / "MINING.json").exists()
    assert (
        main(["validate", "--cases", str(cases), "--strict"]) == 1
    )  # mined labels are not publishable yet
    save_case(defect_case, cases)  # a curator fills them in
    assert main(["validate", "--cases", str(cases), "--strict"]) == 0
    common = ["--cases", str(cases), "--run", str(run)]
    where = ["--upstream-root", str(upstream.path.parent), "--work", str(work)]
    assert (
        main(
            [
                "review",
                *common,
                *where,
                "--reviewer",
                "oracle",
                "--reviewer",
                "silent",
                "--reviewer",
                "hunk-spam",
                "--reviewer",
                "parrot",
            ]
        )
        == 0
    )
    assert main(["judge", *common, *where]) == 0
    assert main(["queue", *common, "--out", str(tmp_path / "queue.jsonl")]) == 0
    assert main(["score", *common, "--bootstrap-reps", "50"]) == 0
    scores = json.loads((run / "scores.json").read_text())
    assert scores["providers"]["oracle"]["metrics"]["catch_rate"]["value"] == 1.0
    assert scores["providers"]["hunk-spam"]["metrics"]["catch_rate"]["value"] == 0.0
    assert scores["providers"]["hunk-spam"]["metrics"]["control_alarm_rate"]["value"] == 1.0
    assert {c["control"]: c["ok"] for c in scores["controls"]}["oracle"] is True
    assert scores["dataset"]["defect_cases"] == 1 and scores["dataset"]["control_cases"] == 1
    assert len(scores["dataset"]["digest"]) == 64
    assert main(["report", *common]) == 0
    page = (run / "report.html").read_text()
    assert page.startswith("<!doctype html>") and "Would the reviewer have stopped" in page
    assert main(["report", *common, "--fragment", "--out", str(tmp_path / "frag.html")]) == 0
    assert "<html" not in (tmp_path / "frag.html").read_text()
    capsys.readouterr()
