"""A tiny upstream repository with one known regression, built fresh for each test session."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

BASE_CART = """def total(items):
    return sum(i.price for i in items)


def page(items, number, size=10):
    start = (number - 1) * size
    return items[start:start + size]
"""

CULPRIT_CART = """def total(items, discount=0):
    subtotal = sum(i.price for i in items)
    return subtotal - subtotal * discount / 100


def page(items, number, size=10):
    start = number * size
    return items[start:start + size]
"""

FIXED_CART = CULPRIT_CART.replace("start = number * size", "start = (number - 1) * size")

# The regression test the fix adds: it fails on the culprit and passes on its parent.
FIX_TESTS = """from shop.cart import page


def test_total():
    assert 1


def first_ten():
    return list(range(10))


def test_first_page_starts_at_the_first_item():
    assert page(list(range(30)), 1) == first_ten()
"""

TAX = """RATES = {"de": 19, "fr": 20}


def tax(amount, country):
    rate = RATES.get(country, 0)
    return amount * rate / 100
"""


class Upstream:
    def __init__(self, path: Path):
        self.path = path
        self.shas: dict[str, str] = {}

    def git(self, *args, date=None, input=None):
        env = dict(
            os.environ,
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_SYSTEM=os.devnull,
            GIT_AUTHOR_NAME="t",
            GIT_AUTHOR_EMAIL="t@example.com",
            GIT_COMMITTER_NAME="t",
            GIT_COMMITTER_EMAIL="t@example.com",
        )
        if date:
            env.update(GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
        return subprocess.run(
            ["git", "-C", str(self.path), *args],
            check=True,
            env=env,
            capture_output=True,
            text=True,
            input=input,
        ).stdout.strip()

    def commit(self, key, message, date, files):
        for rel, content in files.items():
            target = self.path / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        self.git("add", "-A")
        self.git("commit", "-q", "-F", "-", date=date, input=message)
        self.shas[key] = self.git("rev-parse", "HEAD")
        return self.shas[key]


@pytest.fixture(scope="session")
def upstream(tmp_path_factory) -> Upstream:
    repo = Upstream(tmp_path_factory.mktemp("upstream") / "shop")
    repo.path.mkdir()
    repo.git("init", "-q", "--initial-branch=main")
    repo.commit(
        "base",
        "Initial commit",
        "2025-01-01T10:00:00+00:00",
        {
            "shop/cart.py": BASE_CART,
            "tests/test_cart.py": "def test_total():\n    assert True\n",
            ".github/workflows/ci.yml": "on: [push]\n",
            ".coderabbit.yaml": "reviews:\n  profile: assertive\n",
            "README.md": "# shop\n",
        },
    )
    repo.commit(
        "culprit",
        "Fixed #12 -- Added discounts to cart totals. (#34)\n\n"
        "Thanks @alice for the report, see https://tracker.example/12.\n\n"
        "Co-authored-by: Bob <bob@example.com>\n",
        "2025-02-01T10:00:00+00:00",
        {"shop/cart.py": CULPRIT_CART, "tests/test_cart.py": "def test_total():\n    assert 1\n"},
    )
    repo.commit(
        "clean", "Added tax calculation.", "2025-02-10T10:00:00+00:00", {"shop/tax.py": TAX}
    )
    repo.commit(
        "fix",
        f"Fixed #56 -- Fixed pagination offset.\n\nRegression in {repo.shas['culprit']}.\n",
        "2025-06-01T10:00:00+00:00",
        {"shop/cart.py": FIXED_CART, "tests/test_cart.py": FIX_TESTS},
    )
    repo.commit(
        "docs", "Updated the README.", "2025-12-01T10:00:00+00:00", {"README.md": "# shop\n\nHi.\n"}
    )
    return repo


URL = "https://example.com/acme/shop"


@pytest.fixture(scope="session")
def mined(upstream):
    from hindsight import mine

    cases, report = mine.mine_defects(upstream.path, URL, since="2025-05-01")
    return cases, report


@pytest.fixture()
def defect_case(mined):
    """The mined case with a curated rubric, as a fresh copy per test."""
    from hindsight.model import Case, Probe, Rubric

    case = Case.from_dict(mined[0][0].to_dict())
    d = case.defects[0]
    d.summary = "page() now starts at number * size, so page 1 skips the first page of items."
    d.severity = "high"
    d.category = "off-by-one"
    d.rubric = Rubric(
        must=[
            [r"off.by.one", r"number \* size", r"skips?", r"first page"],
            [r"page", r"offset", r"start"],
        ]
    )
    d.probes = [
        Probe(
            "start is computed as number * size, an off-by-one: page 1 begins at item 10.", "hit"
        ),
        Probe("Consider a named constant for the default page size.", "miss"),
    ]
    case.curation = {"status": "curated"}
    return case
