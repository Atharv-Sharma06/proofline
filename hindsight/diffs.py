"""Unified diff parsing. Only what the benchmark needs: which lines changed, where."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

CODE_EXTENSIONS = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".kt": "kotlin",
    ".rb": "ruby",
    ".php": "php",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".hpp": "cpp",
    ".cs": "csharp",
    ".swift": "swift",
    ".scala": "scala",
}

_TEST_HINTS = re.compile(
    r"(^|/)(tests?|testing|__tests__|spec|specs|fixtures|testdata)(/|$)"
    r"|(^|/)test_[^/]*$|_test\.[a-z]+$|\.test\.[a-z]+$|\.spec\.[a-z]+$|(^|/)conftest\.py$"
)


def language_of(path: str) -> str | None:
    dot = path.rfind(".")
    return CODE_EXTENSIONS.get(path[dot:].lower()) if dot != -1 else None


def is_test_path(path: str) -> bool:
    return bool(_TEST_HINTS.search(path))


def is_product_code(path: str) -> bool:
    """Source code that ships, as opposed to tests, docs and configuration."""
    return language_of(path) is not None and not is_test_path(path)


@dataclass
class Hunk:
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    added: list[int] = field(default_factory=list)  # line numbers in the new file
    removed: list[int] = field(default_factory=list)  # line numbers in the old file

    @property
    def new_end(self) -> int:
        return self.new_start + max(self.new_count, 1) - 1


@dataclass
class FileDiff:
    old_path: str | None
    new_path: str | None
    hunks: list[Hunk] = field(default_factory=list)

    @property
    def path(self) -> str:
        return self.new_path or self.old_path or ""

    @property
    def added(self) -> list[int]:
        return [n for h in self.hunks for n in h.added]

    @property
    def removed(self) -> list[int]:
        return [n for h in self.hunks for n in h.removed]


def _strip_prefix(token: str) -> str | None:
    token = token.strip()
    if token == "/dev/null":
        return None
    if token.startswith('"') and token.endswith('"'):
        token = token[1:-1]
    return token[2:] if token[:2] in ("a/", "b/") else token


def parse_unified_diff(text: str) -> list[FileDiff]:
    files: list[FileDiff] = []
    current: FileDiff | None = None
    hunk: Hunk | None = None
    old_no = new_no = 0
    for line in text.splitlines():
        if line.startswith("diff --git "):
            current = FileDiff(None, None)
            files.append(current)
            hunk = None
            continue
        if current is None:
            continue
        if hunk is None and line.startswith("--- "):
            current.old_path = _strip_prefix(line[4:])
            continue
        if hunk is None and line.startswith("+++ "):
            current.new_path = _strip_prefix(line[4:])
            continue
        m = _HUNK.match(line)
        if m:
            hunk = Hunk(
                old_start=int(m.group(1)),
                old_count=int(m.group(2) or 1),
                new_start=int(m.group(3)),
                new_count=int(m.group(4) or 1),
            )
            current.hunks.append(hunk)
            old_no, new_no = hunk.old_start, hunk.new_start
            continue
        if hunk is None:
            continue
        if line.startswith("+"):
            hunk.added.append(new_no)
            new_no += 1
        elif line.startswith("-"):
            hunk.removed.append(old_no)
            old_no += 1
        elif line.startswith("\\"):
            continue  # "\ No newline at end of file"
        else:
            old_no += 1
            new_no += 1
    # Binary files and pure mode changes have no paths from ---/+++ lines.
    return [f for f in files if f.old_path or f.new_path]


def to_ranges(lines: list[int], gap: int = 1) -> list[tuple[int, int]]:
    """Collapse line numbers into inclusive ranges, merging across gaps <= `gap`."""
    ranges: list[tuple[int, int]] = []
    for n in sorted(set(lines)):
        if ranges and n - ranges[-1][1] <= gap:
            ranges[-1] = (ranges[-1][0], n)
        else:
            ranges.append((n, n))
    return ranges


def diff_stats(files: list[FileDiff]) -> dict[str, int]:
    code = [f for f in files if is_product_code(f.path)]
    return {
        "files": len(files),
        "code_files": len(code),
        "additions": sum(len(f.added) for f in files),
        "deletions": sum(len(f.removed) for f in files),
        "code_additions": sum(len(f.added) for f in code),
        "code_deletions": sum(len(f.removed) for f in code),
    }
