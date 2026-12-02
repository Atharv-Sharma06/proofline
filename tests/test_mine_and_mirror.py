import pytest

from hindsight import gitio, mine
from hindsight.diffs import is_product_code, is_test_path, parse_unified_diff, to_ranges
from hindsight.mirror import MirrorError, build_mirror, mirror_diff, scrub_message, verify_mirror
from hindsight.model import validate_case

from .conftest import URL


def test_diff_parser_tracks_line_numbers():
    text = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,3 +1,4 @@\n one\n-two\n+2\n+2b\n three\n"
        "diff --git a/n.py b/n.py\nnew file mode 100644\n--- /dev/null\n+++ b/n.py\n@@ -0,0 +1,2 @@\n+x\n+y\n"
    )
    a, n = parse_unified_diff(text)
    assert (a.path, a.added, a.removed) == ("a.py", [2, 3], [2])
    assert (n.old_path, n.added) == (None, [1, 2])
    assert to_ranges([1, 2, 3, 7, 9], gap=2) == [(1, 3), (7, 9)]


def test_path_classification():
    assert is_product_code("django/db/models/query.py")
    assert not is_product_code("tests/queries/tests.py")
    assert not is_product_code("docs/releases/6.1.txt")
    assert is_test_path("pkg/foo_test.go") and is_test_path("src/a.spec.ts")


def test_attribution_becomes_a_located_case(upstream, mined):
    cases, report = mined
    assert report.attributions == 1 and len(cases) == 1
    case = cases[0]
    assert case.head_sha == upstream.shas["culprit"] and case.base_sha == upstream.shas["base"]
    assert case.evidence.fix_sha == upstream.shas["fix"]
    assert "Regression in" in case.evidence.quote
    assert case.evidence.days_to_fix == 120
    defect = case.defects[0]
    # The fix rewrote exactly one line the culprit added: line 7 of the culprit's cart.py.
    assert defect.anchor == "culprit-lines"
    assert [(loc.path, loc.start, loc.end) for loc in defect.locations] == [("shop/cart.py", 7, 7)]
    assert validate_case(case) == []
    assert validate_case(case, strict=True)  # no rubric yet


def test_label_window_is_about_the_fix_not_the_change(upstream):
    cases, _ = mine.mine_defects(upstream.path, URL, since="2025-07-01")
    assert cases == []  # the culprit is older, but its label landed before the window


def test_reverts_and_shared_blame_are_not_cases(upstream):
    attr = mine.Attribution(
        upstream.shas["fix"],
        "2025-06-01",
        'Revert "Added discounts"',
        "",
        upstream.shas["culprit"],
        "p",
        "q",
    )
    assert (
        mine.build_defect_case(upstream.path, URL, attr, mine.Limits(), prefix="shop")[1]
        == "fix-is-a-revert"
    )
    attr = mine.Attribution(
        upstream.shas["fix"], "2025-06-01", "Fixed", "", upstream.shas["culprit"], "p", "q"
    )
    assert (
        mine.build_defect_case(
            upstream.path, URL, attr, mine.Limits(max_code_additions=1), prefix="shop"
        )[1]
        == "culprit-too-large"
    )


def test_controls_are_unblamed_survivors(upstream, mined):
    controls = mine.mine_controls(
        upstream.path, URL, match=mined[0], since="2025-01-02", min_age_days=120
    )
    assert [c.head_sha for c in controls] == [upstream.shas["clean"]]
    assert controls[0].kind == "control" and not controls[0].defects
    assert validate_case(controls[0]) == []


def test_attribution_rate(upstream):
    rate = mine.attribution_rate(upstream.path, "2025-01-15", "2025-03-01")
    assert rate == {"changes": 2, "blamed": 1, "rate": 0.5}


def test_scrub_removes_what_could_leak_or_notify():
    title, body = scrub_message(
        "Fixed #12 -- Added discounts to cart totals. (#34)",
        "Thanks @alice for the report, see https://tracker.example/12.\n\nPing @bob re #9.\n\nCo-authored-by: Bob <b@x.io>\n",
    )
    assert title == "Added discounts to cart totals."
    assert "@" not in body and "#" not in body and "http" not in body and "Co-authored" not in body
    assert scrub_message("fix(css): handle url() (#123)", "")[0] == "fix(css): handle url()"


def test_mirror_is_faithful_and_holds_no_future(upstream, mined, tmp_path):
    case = mined[0][0]
    mirror = build_mirror(upstream.path, case, tmp_path / "m")
    commits = gitio.git(mirror.path, "rev-list", "--all").split()
    assert len(commits) == 2
    for sha in (upstream.shas["fix"], upstream.shas["culprit"], upstream.shas["base"]):
        assert gitio.rev_parse(mirror.path, sha) is None
    listing = gitio.tree_listing(mirror.path, mirror.head_commit)
    assert "shop/cart.py" in listing
    assert not any(p.startswith(".github/") or p == ".coderabbit.yaml" for p in listing)
    message = gitio.git(mirror.path, "show", "-s", "--format=%B", mirror.head_commit)
    assert (
        message.strip() == "Added discounts to cart totals."
    )  # credits, links and trailers are gone
    assert "number * size" in mirror_diff(mirror)
    assert (mirror.path / "shop" / "cart.py").read_text().count("discount") == 2
    assert (
        "0804" not in mirror.head_branch and mirror.head_branch == "added-discounts-to-cart-totals"
    )


def test_verification_catches_a_tampered_mirror(upstream, mined, tmp_path):
    case = mined[0][0]
    mirror = build_mirror(upstream.path, case, tmp_path / "m")
    (mirror.path / "leak.txt").write_text("the fix is on line 7")
    gitio.git(mirror.path, "add", "leak.txt")
    gitio.git(mirror.path, "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", "oops")
    with pytest.raises(MirrorError, match="holds 3 commits"):
        verify_mirror(upstream.path, case, mirror)
