import math

from hindsight import stats
from hindsight.judge import (
    CommandJudge,
    LexicalJudge,
    adjudication_queue,
    calibrate,
    debrand,
    final_verdicts,
    pool_key,
)
from hindsight.model import Case, Finding, Review, Verdict
from hindsight.score import ScoreConfig, control_checks, score_run


def finding(case, body, line=7, provider="p", trial=0, order=0, path="shop/cart.py", kind="inline"):
    return Finding(provider, case.id, trial, order, body, path, line, kind)


def control_case(case_id="clean-1"):
    return Case(
        id=case_id,
        kind="control",
        repo="r",
        base_sha="a" * 40,
        head_sha="b" * 40,
        title="Added tax calculation.",
        body="",
        language="python",
        head_date="2025-02-10",
    )


# ------------------------------------------------------------------- judge


def test_lexical_judge_needs_the_right_words_in_the_right_place(defect_case):
    judge = LexicalJudge(tolerance=3)
    right = finding(defect_case, "Off-by-one: the start offset skips the first page.")
    vague = finding(defect_case, "Have you considered the edge cases here?")
    elsewhere_full = finding(
        defect_case, "number * size is an off-by-one in the page offset", line=200
    )
    elsewhere_half = finding(defect_case, "number * size looks odd", line=200)
    labels = [
        judge.judge_one(defect_case, f).label
        for f in (right, vague, elsewhere_full, elsewhere_half)
    ]
    assert labels == ["hit", "unjudged", "hit", "unjudged"]


def test_lexical_judge_cannot_credit_an_uncurated_defect(defect_case):
    defect_case.defects[0].rubric.must = []
    assert (
        LexicalJudge().judge_one(defect_case, finding(defect_case, "off-by-one in page")).label
        == "unjudged"
    )


def test_debrand_strips_vendor_markup_but_keeps_the_point():
    body = "<!-- bot:acme v3 -->\n![logo](https://acme.dev/b.svg)\n<details><summary>Why</summary>\nOff by one.\n</details>"
    assert debrand(body) == "Why\nOff by one."


def test_identical_comments_pool_across_providers(defect_case):
    a = finding(defect_case, "Same   text", provider="a")
    b = finding(defect_case, "same text", provider="b", trial=1)
    assert a.id != b.id and pool_key(a) == pool_key(b)


def test_calibration_scores_a_judge_on_probes(defect_case):
    cal = calibrate(LexicalJudge(), [defect_case])
    assert (
        cal["probes"] == 4
    )  # two written, one reference, one alarm; no other case to transplant from
    assert cal["sensitivity"] == 1.0 and cal["specificity"] == 1.0

    class AlwaysHit(LexicalJudge):
        name = "always"

        def judge_one(self, case, f):
            return Verdict(f.id, "hit", case.defects[0].id, self.name)

    bad = calibrate(AlwaysHit(), [defect_case])
    assert bad["specificity"] == 0.0 and len(bad["errors"]) == 2  # the written miss and the alarm


def test_command_judge_is_blind_and_fails_closed(defect_case, tmp_path):
    seen = tmp_path / "prompt.txt"
    ok = CommandJudge(
        f'tee {seen} >/dev/null; echo \'{{"label": "hit", "defect": "d1", "reason": "names the offset"}}\'',
        "stub",
    )
    f = finding(defect_case, "<!-- acme -->start is wrong", provider="acme-review")
    v = ok.judge(defect_case, [f], "DIFF")[0]
    assert (v.label, v.defect, v.source) == ("hit", "d1", "stub")
    prompt = seen.read_text()
    assert "acme" not in prompt and "DIFF" in prompt and "start is wrong" in prompt
    for command in ("exit 3", "echo not json", 'echo \'{"label": "hit", "defect": "zzz"}\''):
        assert CommandJudge(command).judge(defect_case, [f])[0].label == "unjudged"


def test_layers_construction_and_adjudication_precedence(defect_case):
    a = finding(defect_case, "off-by-one in page offset", provider="rev")
    b = finding(defect_case, "something else", provider="rev", order=1)
    c = finding(defect_case, "off-by-one page", provider="parrot")
    lexical = LexicalJudge().judge(defect_case, [a, b, c])
    second = [Verdict(b.id, "noise", None, "llm", "generic")]
    final = final_verdicts([a, b, c], [lexical, second], constructed={"parrot": "noise"})
    assert [final[x.id].label for x in (a, b, c)] == ["hit", "noise", "noise"]
    assert final[c.id].source == "by-construction"  # a judge's opinion of pure noise does not count
    ruled = final_verdicts(
        [a, b, c],
        [lexical, second],
        [{"pool": pool_key(b), "label": "valid", "by": "kim", "note": "real"}],
    )
    assert ruled[b.id].label == "valid" and ruled[b.id].source == "adjudicated:kim"


def test_adjudication_queue_is_pooled_and_blind(defect_case):
    fs = [finding(defect_case, "Maybe add logging", provider=p) for p in ("a", "b")]
    verdicts = final_verdicts(fs, [])
    queue = adjudication_queue({defect_case.id: defect_case}, fs, verdicts)
    assert len(queue) == 1 and queue[0]["raised_by_n"] == 2
    assert "provider" not in queue[0] and "a" not in queue[0].values()


# ------------------------------------------------------------------- stats


def test_small_sample_statistics():
    assert stats.sign_test([1, 1, 1, 1, 1, 1]) == 2 * 0.5**6
    assert stats.sign_test([0, 0]) == 1.0
    assert stats.holm([0.01, 0.04, 0.03]) == [0.03, 0.06, 0.06]
    lo, hi = stats.interval([float(i) for i in range(101)])
    assert math.isclose(lo, 2.5) and math.isclose(hi, 97.5)
    assert math.isclose(stats.wilson_halfwidth(19), 0.205, abs_tol=0.005)


# ------------------------------------------------------------------- score


def scored(case, clean, findings, reviews, adjudications=None, constructed=None, **cfg):
    layers = [LexicalJudge().judge(case, [f for f in findings if f.case == case.id])]
    verdicts = final_verdicts(findings, layers, adjudications, constructed)
    config = ScoreConfig(bootstrap_reps=50, **cfg)
    return score_run([case, clean], findings, reviews, verdicts, config), verdicts


def test_scores_follow_from_first_principles(defect_case):
    clean = control_case()
    hit = finding(defect_case, "off-by-one in the page offset", provider="good")
    extra = finding(defect_case, "rename this", provider="good", order=1, line=2)
    on_clean = Finding("good", clean.id, 0, 0, "tax rates should be Decimal", "shop/tax.py", 5)
    reviews = [
        Review("good", defect_case.id, 0, "reviewed", 2, 30.0),
        Review("good", clean.id, 0, "reviewed", 1, 50.0),
        Review("absent", defect_case.id, 0, "no_response"),
        Review("absent", clean.id, 0, "no_response"),
    ]
    adjudications = [
        {"finding": on_clean.id, "label": "valid", "by": "t"},
        {"finding": extra.id, "label": "noise", "by": "t"},
    ]
    scores, _ = scored(
        defect_case,
        clean,
        [hit, extra, on_clean],
        reviews,
        adjudications,
        prevalence=0.2,
        noise_cost_min=5.0,
        valid_value_min=10.0,
    )
    good = scores["providers"]["good"]["metrics"]
    assert good["catch_rate"]["value"] == 1.0
    assert good["noise_per_pr"]["value"] == 0.5  # one noise comment over two pull requests
    assert good["signal_ratio"]["value"] == 2 / 3  # hit + valid of three comments
    assert (
        good["control_alarm_rate"]["value"] == 0.0
    )  # the only comment on the clean change was real
    # 0.2 * (480 for a high-severity catch - 5 for one noise comment) + 0.8 * (10 for one valid comment)
    assert math.isclose(good["net_min_per_pr"]["value"], 0.2 * 475 + 0.8 * 10)
    # field signal: (0.2 * 1 + 0.8 * 1) signal comments over (0.2 * 2 + 0.8 * 1) comments
    assert math.isclose(good["field_signal_ratio"]["value"], 1.0 / 1.2)
    assert scores["providers"]["good"]["latency_median_s"] == 40.0
    absent = scores["providers"]["absent"]["metrics"]
    assert absent["response_rate"]["value"] == 0.0 and absent["catch_rate"]["value"] == 0.0


def test_attention_budget_buries_a_late_catch(defect_case):
    clean = control_case()
    noise = [finding(defect_case, f"nit {i}", provider="loud", order=i, line=1) for i in range(5)]
    late = finding(defect_case, "off-by-one in the page offset", provider="loud", order=5)
    reviews = [
        Review("loud", defect_case.id, 0, "reviewed"),
        Review("loud", clean.id, 0, "reviewed"),
    ]
    scores, _ = scored(defect_case, clean, [*noise, late], reviews, attention_k=3)
    m = scores["providers"]["loud"]["metrics"]
    assert m["catch_rate"]["value"] == 1.0 and m["catch_at_k"]["value"] == 0.0


def test_a_walkthrough_is_neither_signal_nor_noise_until_ruled(defect_case):
    clean = control_case()
    summary = finding(
        defect_case,
        "## Walkthrough\nThis PR adds discounts.",
        provider="s",
        path=None,
        line=None,
        kind="summary",
    )
    reviews = [Review("s", defect_case.id, 0, "reviewed"), Review("s", clean.id, 0, "reviewed")]
    scores, _ = scored(defect_case, clean, [summary], reviews)
    assert scores["providers"]["s"]["metrics"]["comments_per_pr"]["value"] == 0.0
    scores, _ = scored(
        defect_case,
        clean,
        [summary],
        reviews,
        [{"finding": summary.id, "label": "noise", "by": "t"}],
    )
    assert scores["providers"]["s"]["metrics"]["noise_per_pr"]["value"] == 0.5


def test_trials_average_and_pairs_are_compared(defect_case):
    clean = control_case()
    flaky = [finding(defect_case, "off-by-one in the page offset", provider="flaky", trial=0)]
    steady = [
        finding(defect_case, "off-by-one in the page offset", provider="steady", trial=t)
        for t in (0, 1)
    ]
    reviews = [
        Review(p, c, t, "reviewed")
        for p in ("flaky", "steady")
        for c in (defect_case.id, clean.id)
        for t in (0, 1)
    ]
    scores, _ = scored(defect_case, clean, flaky + steady, reviews)
    assert scores["providers"]["flaky"]["metrics"]["catch_rate"]["value"] == 0.5
    assert (
        scores["providers"]["flaky"]["caught_always"],
        scores["providers"]["flaky"]["caught_ever"],
    ) == (0, 1)
    assert scores["providers"]["steady"]["caught_always"] == 1
    pair = scores["pairwise"][0]
    assert (pair["a"], pair["b"]) == ("flaky", "steady") and pair["cases_b_better"] == 1
    assert pair["sign_p"] == 1.0  # one case can never separate two reviewers


def test_control_checks_report_judge_gameability(defect_case):
    clean = control_case()
    parrot = finding(
        defect_case,
        "The change to `page`, `start` may be incorrect: off-by-one?",
        provider="parrot",
    )
    oracle = finding(defect_case, defect_case.defects[0].summary, provider="oracle")
    findings = [parrot, oracle]
    reviews = [
        Review(p, c, 0, "reviewed")
        for p in ("parrot", "oracle", "silent")
        for c in (defect_case.id, clean.id)
    ]
    scores, _ = scored(defect_case, clean, findings, reviews, constructed={"parrot": "noise"})
    meta = {
        "providers": {
            "parrot": {"kind": "control", "constructed_label": "noise"},
            "oracle": {"kind": "control"},
            "silent": {"kind": "control"},
        }
    }
    judged = final_verdicts(findings, [LexicalJudge().judge(defect_case, findings)])
    checks = {
        c["control"]: c
        for c in control_checks([defect_case, clean], findings, judged, scores, meta)
    }
    assert (
        scores["providers"]["parrot"]["metrics"]["catch_rate"]["value"] == 0.0
    )  # leaderboard stays clean
    assert (
        not checks["parrot"]["ok"] and checks["parrot"]["false_credit"] == 1.0
    )  # and the judge is exposed
    assert checks["oracle"]["ok"] and checks["silent"]["ok"]


def test_case_digest_tracks_content_not_formatting(defect_case, tmp_path):
    import json

    from hindsight.model import cases_digest, load_cases, save_case

    clean = control_case()
    before = cases_digest([defect_case, clean])
    assert before == cases_digest([clean, defect_case])  # order does not matter
    save_case(defect_case, tmp_path)
    path = tmp_path / f"{defect_case.id}.json"
    path.write_text(json.dumps(json.loads(path.read_text())))  # reformatted on disk
    assert cases_digest([*load_cases(tmp_path), clean]) == before
    defect_case.defects[0].severity = "low"  # a label edit after the fact
    assert cases_digest([defect_case, clean]) != before
