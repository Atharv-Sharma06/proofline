"""Check each label by running the regression test that its fix added.

A label says three things: this change introduced a defect, the defect is the
one described, and the fix removed it. The first and last can be tested. For
every defect, the tests the fix added or changed are run against three trees:

    fix       the fix itself                       the tests must pass
    culprit   the change under review, plus the    at least one must fail
              fix's versions of the test files
    parent    the commit before the change, plus   that same test must pass
              the fix's versions of the test files

Fails on the change and passes on its parent: the change introduced what the
test detects. The failure message is kept with the result, so a curator can
compare it with the written summary. That is how the pilot's one wrong label
would have been caught before any reviewer ran.

Only test files are carried over; the code under test is each tree's own.
"""

from __future__ import annotations

import ast
import io
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from . import gitio
from .diffs import is_test_path, parse_unified_diff
from .model import Case, Defect

PASS, FAIL, ERROR, SKIP, MISSING = "pass", "fail", "error", "skip", "missing"


@dataclass(frozen=True)
class NamedTest:
    path: str
    cls: str | None
    name: str


@dataclass
class Runner:
    """How to run named tests in one project and read the results."""

    name: str
    test_id: Callable[[NamedTest], str]
    command: Callable[[str, list[str], list[str]], list[str]]  # (python, test ids, extra args)
    parse: Callable[[str], tuple[dict[str, str], dict[str, str]]]
    env: Callable[[Path], dict[str, str]] = lambda tree: {}


# ------------------------------------------------------------------ django

_TEST_START = re.compile(r"^(\w+) \(([\w.]+)\)")
_TEST_RESULT = re.compile(
    r"\.\.\. (ok|FAIL|ERROR|skipped|expected failure|unexpected success)\b(?: ['\"](.*)['\"])?"
)
_UNITTEST_BLOCK = re.compile(r"^(FAIL|ERROR): (\w+) \(([\w.]+)\)", re.M)
_EXCEPTION_LINE = re.compile(r"^[\w.]*(?:Error|Exception|Warning|Failure|Exit)\b:?")
_WORDS = {
    "ok": PASS,
    "FAIL": FAIL,
    "ERROR": ERROR,
    "skipped": SKIP,
    "expected failure": PASS,
    "unexpected success": FAIL,
}


def _unittest_parse(output: str) -> tuple[dict[str, str], dict[str, str]]:
    """Statuses and a one-line failure summary per test, from verbose unittest output.

    A test with a docstring prints its name on one line and the docstring and
    result on the next, so a result is attached to the last test name seen.
    """
    status: dict[str, str] = {}
    reasons: dict[str, str] = {}
    current = None
    for line in output.splitlines():
        start = _TEST_START.match(line)
        if start:
            current = start.group(2)
        word = _TEST_RESULT.search(line) if current else None
        if word:
            status[current] = _WORDS[word.group(1)]
            if word.group(1) == "skipped" and word.group(2):
                reasons[current] = f"skipped: {word.group(2)}"[:300]
            current = None
    for block in re.split(r"^={50,}$", output, flags=re.M):
        m = _UNITTEST_BLOCK.search(block)
        if not m:
            continue
        test_id = m.group(3)
        status[test_id] = FAIL if m.group(1) == "FAIL" else ERROR
        parts = re.split(r"^-{50,}$", block, flags=re.M)
        lines = [
            ln.strip() for ln in (parts[1] if len(parts) > 1 else block).splitlines() if ln.strip()
        ]
        if lines and test_id not in reasons:
            # Keep the chain: the exception the test died with first, then what it
            # was raised while handling ("a <- b"). The last one is often only a
            # consequence ("'NoneType' has no attribute ...") of the one that matters.
            named = list(dict.fromkeys(ln for ln in lines if _EXCEPTION_LINE.match(ln)))
            chain = " <- ".join(reversed(named[-3:])) if named else lines[-1]
            reasons[test_id] = chain[:400]
    return status, reasons


def _django_id(ref: NamedTest) -> str:
    module = ref.path.removeprefix("tests/").removesuffix(".py").replace("/", ".")
    return ".".join(x for x in (module, ref.cls, ref.name) if x)


DJANGO = Runner(
    name="django",
    test_id=_django_id,
    command=lambda python, ids, extra: [
        python,
        "tests/runtests.py",
        "--parallel=1",
        "--noinput",
        "-v",
        "2",
        *extra,
        *ids,
    ],
    parse=_unittest_parse,
    env=lambda tree: {"PYTHONPATH": str(tree)},
)


# ------------------------------------------------------------------ pytest

_PYTEST_RESULT = re.compile(r"^(\S+::\S+) (PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)", re.M)
_PYTEST_SHORT = re.compile(r"^(FAILED|ERROR) (\S+::\S+) - (.*)$", re.M)


def _pytest_parse(output: str) -> tuple[dict[str, str], dict[str, str]]:
    words = {
        "PASSED": PASS,
        "FAILED": FAIL,
        "ERROR": ERROR,
        "SKIPPED": SKIP,
        "XFAIL": PASS,
        "XPASS": FAIL,
    }
    status = {test_id: words[w] for test_id, w in _PYTEST_RESULT.findall(output)}
    reasons = {test_id: why[:300] for _w, test_id, why in _PYTEST_SHORT.findall(output)}
    return status, reasons


PYTEST = Runner(
    name="pytest",
    test_id=lambda ref: "::".join(x for x in (ref.path, ref.cls, ref.name) if x),
    command=lambda python, ids, extra: [
        python,
        "-m",
        "pytest",
        "-v",
        "-rfE",
        "-p",
        "no:cacheprovider",
        *extra,
        *ids,
    ],
    parse=_pytest_parse,
    # pytest cuts its failure summary to the terminal width.
    env=lambda tree: {"COLUMNS": "400"},
)

RUNNERS = {r.name: r for r in (DJANGO, PYTEST)}


# --------------------------------------------------------- choosing tests


def _span(node) -> tuple[int, int]:
    """First and last line of a definition, decorators included."""
    return min(
        [node.lineno] + [d.lineno for d in node.decorator_list]
    ), node.end_lineno or node.lineno


def _find(body, name: str, kinds):
    return next((n for n in body if isinstance(n, kinds) and n.name == name), None)


_FUNC = (ast.FunctionDef, ast.AsyncFunctionDef)


def transplant(fix_source: str, target_source: str, refs: list[NamedTest]) -> str | None:
    """`target_source` with the tests in `refs` replaced by, or added from, the fix's version.

    Everything else in the target file stays as it was in that tree, so the
    test runs against that tree's helpers and fixtures. Imports the fix's file
    has and the target lacks are added one name at a time, each guarded, so a
    name that does not exist yet in an older tree cannot break the module.
    Returns None when either file does not parse.
    """
    try:
        fix_tree, target_tree = ast.parse(fix_source), ast.parse(target_source)
    except SyntaxError:
        return None
    fix_lines = fix_source.splitlines(keepends=True)
    lines = target_source.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    edits: list[
        tuple[int, int, list[str]]
    ] = []  # (start, end) 1-based inclusive; end = start - 1 inserts
    appended: set[str] = set()
    for ref in refs:
        if ref.cls:
            fix_cls = _find(fix_tree.body, ref.cls, ast.ClassDef)
            fix_fn = _find(fix_cls.body, ref.name, _FUNC) if fix_cls else None
            if fix_fn is None:
                continue
            target_cls = _find(target_tree.body, ref.cls, ast.ClassDef)
            if target_cls is None:
                if ref.cls not in appended:
                    start, end = _span(fix_cls)
                    edits.append(
                        (len(lines) + 1, len(lines), ["\n\n", *fix_lines[start - 1 : end]])
                    )
                    appended.add(ref.cls)
                continue
            start, end = _span(fix_fn)
            text = fix_lines[start - 1 : end]
            existing = _find(target_cls.body, ref.name, _FUNC)
            if existing is not None:
                edits.append((*_span(existing), text))
            else:
                at = (target_cls.end_lineno or target_cls.lineno) + 1
                edits.append((at, at - 1, ["\n", *text]))
        else:
            fix_fn = _find(fix_tree.body, ref.name, _FUNC)
            if fix_fn is None:
                continue
            start, end = _span(fix_fn)
            text = fix_lines[start - 1 : end]
            existing = _find(target_tree.body, ref.name, _FUNC)
            if existing is not None:
                edits.append((*_span(existing), text))
            else:
                edits.append((len(lines) + 1, len(lines), ["\n\n", *text]))

    def single_imports(tree) -> list[tuple[str, str]]:
        found = []
        for node in tree.body:
            if isinstance(node, ast.Import):
                found += [
                    (
                        f"import {a.name}" + (f" as {a.asname}" if a.asname else ""),
                        a.asname or a.name,
                    )
                    for a in node.names
                ]
            elif isinstance(node, ast.ImportFrom) and (node.module or node.level):
                source = "." * node.level + (node.module or "")
                found += [
                    (
                        f"from {source} import {a.name}" + (f" as {a.asname}" if a.asname else ""),
                        a.asname or a.name,
                    )
                    for a in node.names
                    if a.name != "*"
                ]
        return found

    have = {stmt for stmt, _ in single_imports(target_tree)}
    missing = [stmt for stmt, _ in single_imports(fix_tree) if stmt not in have]
    if missing:
        last_import = max(
            (
                n.end_lineno or n.lineno
                for n in target_tree.body
                if isinstance(n, (ast.Import, ast.ImportFrom))
            ),
            default=0,
        )
        guarded = [f"try:\n    {stmt}\nexcept ImportError:\n    pass\n" for stmt in missing]
        edits.append((last_import + 1, last_import, guarded))
    # Bottom-up, so earlier line numbers stay valid; edits at the same line in
    # reverse order of creation, so inserted definitions keep the order they were named in.
    ordered = sorted(enumerate(edits), key=lambda ie: (ie[1][0], ie[0]), reverse=True)
    for _, (start, end, text) in ordered:
        lines[start - 1 : end] = text
    return "".join(lines)


def touched_tests(
    repo: Path,
    fix: str,
) -> tuple[list[NamedTest], dict[str, str | None], list[NamedTest]]:
    """The tests a fix added or changed, the fix's version of every test file it
    touched, and the non-test functions it added or changed in those files
    (helpers the tests call, which have to travel with them).

    A test counts as touched when a line the fix added falls inside it,
    decorators included (Django's template tests declare their templates in
    a decorator).
    """
    files = parse_unified_diff(gitio.unified_diff(repo, f"{fix}^", fix, context=0))
    overlay: dict[str, str | None] = {}
    refs: list[NamedTest] = []
    helpers: list[NamedTest] = []
    for f in files:
        path = f.new_path or f.old_path
        if not path or not is_test_path(path):
            continue
        overlay[path] = None if f.new_path is None else gitio.git(repo, "show", f"{fix}:{path}")
        if not (f.new_path and path.endswith(".py") and f.added):
            continue
        try:
            module = ast.parse(overlay[path] or "")
        except SyntaxError:
            continue
        added = set(f.added)

        def touched(node, added=added) -> bool:
            start = min([node.lineno] + [d.lineno for d in node.decorator_list])
            return any(start <= n <= (node.end_lineno or node.lineno) for n in added)

        for node in module.body:
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, _FUNC) and touched(item):
                        target = refs if item.name.startswith("test") else helpers
                        target.append(NamedTest(path, node.name, item.name))
            elif isinstance(node, _FUNC) and touched(node):
                (refs if node.name.startswith("test") else helpers).append(
                    NamedTest(path, None, node.name)
                )
    return list(dict.fromkeys(refs)), overlay, list(dict.fromkeys(helpers))


# ----------------------------------------------------------------- running


def _materialise(repo: Path, rev: str, dest: Path, overlay: dict[str, str | None]) -> None:
    proc = subprocess.run(
        ["git", "-C", str(repo), "archive", "--format=tar", rev], capture_output=True
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git archive {rev}: {proc.stderr.decode(errors='replace')[:200]}")
    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tar:
        tar.extractall(dest, filter="tar")
    for path, content in overlay.items():
        target = dest / path
        if content is None:
            target.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)


def run_tests(
    repo: Path,
    rev: str,
    overlay: dict[str, str | None],
    ids: list[str],
    runner: Runner,
    python: str,
    timeout: int = 900,
    extra: tuple[str, ...] = (),
) -> tuple[dict[str, str], dict[str, str], str]:
    """Run `ids` on `rev` with `overlay` applied. Returns (status, failure line, raw output)."""
    with tempfile.TemporaryDirectory(prefix="hindsight-check-") as tmp:
        tree = Path(tmp)
        _materialise(repo, rev, tree, overlay)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTHON", "DJANGO_"))}
        env.update(runner.env(tree))
        try:
            proc = subprocess.run(
                runner.command(python, ids, list(extra)),
                cwd=tree,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            output = proc.stdout + proc.stderr
        except subprocess.TimeoutExpired as exc:
            output = f"timed out after {timeout}s\n{exc.stdout or ''}{exc.stderr or ''}"
    status, reasons = runner.parse(output)
    return {i: status.get(i, MISSING) for i in ids}, reasons, output


@dataclass
class CheckResult:
    case: str
    defect: str
    fix: str
    status: str
    tests: list[str] = field(default_factory=list)
    at_fix: dict[str, str] = field(default_factory=dict)
    at_culprit: dict[str, str] = field(default_factory=dict)
    at_parent: dict[str, str] = field(default_factory=dict)
    failure: str | None = None  # how the regression test fails on the change
    parent_failure: str | None = None  # how it fails on the parent, when it does
    detail: str = ""

    def to_record(self, runner: str) -> dict:
        return {
            "status": self.status,
            "runner": runner,
            "fix": self.fix,
            "checked": date.today().isoformat(),
            "tests": {
                t: {
                    "fix": self.at_fix.get(t),
                    "culprit": self.at_culprit.get(t),
                    "parent": self.at_parent.get(t),
                }
                for t in self.tests
            },
            "failure": self.failure,
            "parent_failure": self.parent_failure,
            "detail": self.detail,
        }


def check_defect(
    repo: Path,
    case: Case,
    defect: Defect,
    runner: Runner,
    python: str,
    extra: tuple[str, ...] = (),
) -> CheckResult:
    fix = defect.fix_sha or (case.evidence.fix_sha if case.evidence else "")
    result = CheckResult(case.id, defect.id, fix, "no-test")
    refs, overlay, helpers = touched_tests(repo, fix)
    if not refs:
        result.detail = "the fix added or changed no test function"
        return result
    ids = list(dict.fromkeys(runner.test_id(r) for r in refs))
    result.tests = ids

    result.at_fix, reasons, output = run_tests(repo, fix, {}, ids, runner, python, extra=extra)
    ran = {t: s for t, s in result.at_fix.items() if s != SKIP}
    if not ran:
        why = next((reasons[t] for t in ids if t in reasons), "no reason given")
        result.status, result.detail = "skipped", f"every test was skipped on the fix here ({why})"
        return result
    broken = [t for t, s in ran.items() if s != PASS]
    if len(broken) == len(ran):
        result.status = "broken"
        result.detail = (
            reasons.get(broken[0]) or output.strip().splitlines()[-1:] or ["no output"]
        )[0][:300]
        return result
    usable = [t for t, s in ran.items() if s == PASS]

    def run_on(rev: str, ids: list[str]) -> tuple[dict[str, str], dict[str, str]]:
        """Transplanted tests first; whole fix files if that leaves tests unable to run."""
        by_path: dict[str, list[NamedTest]] = {}
        for ref in helpers + refs:
            by_path.setdefault(ref.path, []).append(ref)
        precise: dict[str, str | None] = {}
        for path, content in overlay.items():
            current = gitio.git(repo, "show", f"{rev}:{path}", check=False) if content else ""
            merged = (
                transplant(content, current, by_path[path])
                if content and current and path in by_path
                else None
            )
            precise[path] = merged if merged is not None else content
        status, reasons, _ = run_tests(repo, rev, precise, ids, runner, python, extra=extra)
        if any(s == MISSING for s in status.values()) and precise != overlay:
            whole, whole_reasons, _ = run_tests(
                repo, rev, overlay, ids, runner, python, extra=extra
            )
            if sum(s == MISSING for s in whole.values()) < sum(
                s == MISSING for s in status.values()
            ):
                return whole, whole_reasons
        return status, reasons

    result.at_culprit, culprit_reasons = run_on(case.head_sha, usable)
    failing = [t for t in usable if result.at_culprit[t] in (FAIL, ERROR)]
    if not failing:
        if any(result.at_culprit[t] == MISSING for t in usable):
            result.status = "cannot-run"
            result.detail = "the fix's tests could not be loaded on the change's tree"
        else:
            result.status = "not-reproduced"
            result.detail = "every test that passes on the fix also passes on the change"
        return result

    result.at_parent, parent_reasons = run_on(case.base_sha, failing)
    introduced = [t for t in failing if result.at_parent[t] == PASS]
    # Report the failure of a test that isolates the change, not of any failing test.
    shown = introduced or failing
    result.failure = next((culprit_reasons[t] for t in shown if t in culprit_reasons), None)
    if introduced:
        result.status = "confirmed"
        result.detail = f"{len(introduced)} of {len(failing)} failing test(s) pass on the parent"
    else:
        result.parent_failure = next(
            (parent_reasons[t] for t in failing if t in parent_reasons), None
        )
        if result.parent_failure is not None and result.parent_failure != result.failure:
            # Typical when the regression sits in behaviour the change itself added:
            # the parent fails for lack of the feature, the change fails with the bug.
            result.status = "different-failure"
            result.detail = "fails on the parent too, but with a different error; compare the change's failure with the label"
        else:
            result.status = "fails-before"
            result.detail = (
                "fails on the parent with the same error: the test cannot isolate this change"
            )
    return result


def check_cases(
    repo_for: Callable[[Case], Path],
    cases: list[Case],
    runner: Runner,
    python: str,
    jobs: int = 4,
    extra: tuple[str, ...] = (),
    log: Callable[[str], None] = print,
) -> list[CheckResult]:
    work = [(c, d) for c in cases if c.kind == "defect" for d in c.defects]

    def one(item: tuple[Case, Defect]) -> CheckResult:
        case, defect = item
        try:
            result = check_defect(repo_for(case), case, defect, runner, python, extra)
        except Exception as exc:  # one broken checkout must not stop the others
            result = CheckResult(
                case.id,
                defect.id,
                defect.fix_sha or "",
                "broken",
                detail=f"{type(exc).__name__}: {exc}"[:300],
            )
        log(f"  {result.status:<15} {case.id}/{defect.id}  {result.failure or result.detail}"[:160])
        return result

    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        return list(pool.map(one, work))


def python_for(path: str | None) -> str:
    """The interpreter to run tests with; it needs the project's test dependencies."""
    if path:
        found = shutil.which(path) or (path if Path(path).exists() else None)
        if not found:
            raise SystemExit(f"no python interpreter at {path}")
        return str(Path(found).absolute())  # tests run from a temporary directory
    found = shutil.which("python3") or shutil.which("python")
    if not found:
        raise SystemExit("no python interpreter found; pass --python")
    return found
