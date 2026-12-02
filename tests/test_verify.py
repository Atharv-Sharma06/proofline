import ast
import sys

from hindsight.model import validate_case
from hindsight.verify import (
    PYTEST,
    NamedTest,
    _pytest_parse,
    _unittest_parse,
    check_defect,
    touched_tests,
    transplant,
)

UNITTEST_OUTPUT = """\
test_plain (app.tests.T.test_plain) ... ok
test_documented (app.tests.T.test_documented)
Checks something documented. ... FAIL
test_skipped (app.tests.T.test_skipped) ... skipped 'Database doesn't support feature(s): x'
test_crash (app.tests.T.test_crash) ... ERROR

======================================================================
ERROR: test_crash (app.tests.T.test_crash)
----------------------------------------------------------------------
Traceback (most recent call last):
  File "x.py", line 1, in test_crash
KeyError: 'x'

During handling of the above exception, another exception occurred:

Traceback (most recent call last):
  File "x.py", line 2, in test_crash
AttributeError: 'NoneType' object has no attribute 'engine'

======================================================================
FAIL: test_documented (app.tests.T.test_documented)
Checks something documented.
----------------------------------------------------------------------
Traceback (most recent call last):
  File "x.py", line 3, in test_documented
AssertionError: 1 != 2

----------------------------------------------------------------------
Ran 4 tests in 0.010s
"""


def test_unittest_output_is_read_per_test():
    status, reasons = _unittest_parse(UNITTEST_OUTPUT)
    assert status == {
        "app.tests.T.test_plain": "pass",
        "app.tests.T.test_documented": "fail",  # result on the line after the docstring
        "app.tests.T.test_skipped": "skip",
        "app.tests.T.test_crash": "error",
    }
    assert reasons["app.tests.T.test_documented"] == "AssertionError: 1 != 2"
    # The exception the test died with first, then the one it was raised while handling.
    assert reasons["app.tests.T.test_crash"] == (
        "AttributeError: 'NoneType' object has no attribute 'engine' <- KeyError: 'x'"
    )
    assert reasons["app.tests.T.test_skipped"].startswith("skipped: Database doesn't support")


def test_pytest_output_is_read_per_test():
    status, reasons = _pytest_parse(
        "tests/t.py::test_a PASSED [50%]\ntests/t.py::C::test_b FAILED [100%]\n"
        "FAILED tests/t.py::C::test_b - AssertionError: assert 1 == 2\n"
    )
    assert status == {"tests/t.py::test_a": "pass", "tests/t.py::C::test_b": "fail"}
    assert reasons == {"tests/t.py::C::test_b": "AssertionError: assert 1 == 2"}


TARGET = """import os


class Checks:
    def setUp(self):
        self.ready = True

    def test_old(self):
        assert False


def unrelated():
    return 1
"""

FIX = """import os
from .helpers import build
from .models import Thing as T


class Checks:
    def setUp(self):
        self.ready = True

    def make(self):
        return build()

    @staticmethod
    def test_old():
        assert True

    def test_new(self):
        assert self.make()


class Added:
    def test_brand_new(self):
        assert T
"""


def test_transplant_moves_only_the_named_tests_and_their_helpers():
    refs = [
        NamedTest("t.py", "Checks", "test_old"),
        NamedTest("t.py", "Checks", "test_new"),
        NamedTest("t.py", "Checks", "make"),
        NamedTest("t.py", "Added", "test_brand_new"),
    ]
    merged = transplant(FIX, TARGET, refs)
    tree = ast.parse(merged)  # still valid Python
    checks = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Checks")
    names = [n.name for n in checks.body if isinstance(n, ast.FunctionDef)]
    assert names == [
        "setUp",
        "test_old",
        "test_new",
        "make",
    ]  # replaced in place, new ones appended
    assert (
        "@staticmethod\n    def test_old():\n        assert True" in merged
    )  # decorators travel too
    assert "def unrelated():" in merged  # the target's own code is kept
    assert "class Added:" in merged
    # Imports the target lacks arrive guarded, one name at a time; existing ones are not repeated.
    assert "try:\n    from .helpers import build\nexcept ImportError:\n    pass" in merged
    assert "from .models import Thing as T" in merged
    assert merged.count("import os") == 1
    assert transplant("def broken(:", TARGET, refs) is None


def test_touched_tests_and_helpers_are_found_from_the_fix(upstream, mined):
    case = mined[0][0]
    refs, overlay, helpers = touched_tests(upstream.path, case.evidence.fix_sha)
    assert refs == [
        NamedTest("tests/test_cart.py", None, "test_first_page_starts_at_the_first_item")
    ]
    assert helpers == [NamedTest("tests/test_cart.py", None, "first_ten")]
    assert list(overlay) == ["tests/test_cart.py"]


def test_a_true_label_is_confirmed_end_to_end(upstream, mined):
    case = mined[0][0]
    result = check_defect(upstream.path, case, case.defects[0], PYTEST, sys.executable)
    test = "tests/test_cart.py::test_first_page_starts_at_the_first_item"
    assert result.status == "confirmed", result.detail
    assert (result.at_fix[test], result.at_culprit[test], result.at_parent[test]) == (
        "pass",
        "fail",
        "pass",
    )
    assert "AssertionError" in result.failure
    case.defects[0].check = result.to_record("pytest")
    assert validate_case(case) == []


def test_a_label_pinned_on_the_wrong_change_is_not_confirmed(upstream, mined):
    # Blame the clean tax change for the pagination regression: the fix's test passes on it.
    case = mined[0][0]
    wrong = type(case).from_dict(
        {**case.to_dict(), "head_sha": upstream.shas["clean"], "base_sha": upstream.shas["culprit"]}
    )
    result = check_defect(upstream.path, wrong, wrong.defects[0], PYTEST, sys.executable)
    assert (
        result.status == "fails-before"
    )  # same failure on both sides: nothing isolates this change
    assert result.parent_failure == result.failure
