import json

from hindsight.judge import pool_key
from hindsight.model import Finding, Review, write_jsonl
from hindsight.report import render
from hindsight.run import Run
from hindsight.score import ScoreConfig

SECRET = "Tokens are compared with ==, so a timing attack can recover them byte by byte."


def make_run(tmp_path, defect_case):
    run = Run(tmp_path / "run")
    found = [
        Finding("rev", defect_case.id, 0, 0, SECRET, "shop/cart.py", 3),
        Finding("rev", defect_case.id, 0, 1, "off-by-one in the page offset", "shop/cart.py", 7),
    ]
    run.write_provider(
        "rev", found, [Review("rev", defect_case.id, 0, "reviewed", 2)], {"kind": "local"}
    )
    return run, found


def test_withheld_comments_are_redacted_but_still_count(tmp_path, defect_case):
    run, (secret, hit) = make_run(tmp_path, defect_case)
    write_jsonl(
        run.adjudication_path,
        [
            {
                "pool": pool_key(secret),
                "label": "valid",
                "by": "kim",
                "note": "reproduced: " + SECRET,
                "embargo": "reported to the project's security team",
            },
            {"finding": hit.id, "label": "hit", "defect": "d1", "by": "kim"},
        ],
    )
    assert run.embargoed() == {secret.id: "reported to the project's security team"}
    assert run.redact() == 1 and run.redact() == 0  # idempotent

    on_disk = (run.path / "findings" / "rev.jsonl").read_text() + run.adjudication_path.read_text()
    assert SECRET not in on_disk and "sha256 of the original text" in on_disk
    resolved = run.resolved()
    assert resolved[secret.id].label == "valid"  # the ruling survives under the finding id
    assert run.embargoed() == {secret.id: "reported to the project's security team"}

    scores = run.score([defect_case], ScoreConfig(bootstrap_reps=10))
    assert scores["providers"]["rev"]["metrics"]["signal_ratio"]["value"] == 1.0
    page = render(scores, [defect_case], run.findings(), resolved, withheld=run.embargoed())
    assert SECRET not in page and "Withheld: reported to the project" in page
    json.dumps(scores)  # serialisable as written to scores.json
