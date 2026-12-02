"""Build the repository a reviewer actually sees.

The upstream repository cannot be forked for a replay: its history contains the
fix, the ticket discussion and the release notes that explain the bug. Any
reviewer with code search would be reading the answer key.

A mirror is a fresh repository with exactly two commits:

    base   the upstream tree at parent(culprit), squashed, history removed
    head   the upstream tree at the culprit, carrying the original message

Nothing later than the culprit exists in it, by construction, and `verify`
proves it: the trees are compared blob-for-blob against upstream, and the
object database is checked to hold nothing but those two commits.
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from . import gitio
from .model import Case

# Paths removed from both trees before the reviewer sees them.
#
#   .github/         upstream CI would run (and comment) on every replayed PR,
#                    and CODEOWNERS would page real maintainers
#   vendor configs   every provider is measured at its defaults; a config file
#                    committed for one tool must not tune it and not the others
DEFAULT_STRIP = (
    r"^\.github/",
    r"^\.gitlab-ci\.yml$",
    r"^\.circleci/",
    r"^\.coderabbit\.ya?ml$",
    r"^\.cursor/",
    r"^\.cursorrules$",
    r"^greptile\.json$",
    r"^\.sourcery\.ya?ml$",
    r"^\.pr_agent\.toml$",
    r"^\.ellipsis\.ya?ml$",
    r"^\.korbit-config\.ya?ml$",
    r"^cubic\.ya?ml$",
    r"^\.codex/",
    r"^\.claude/",
    r"^\.?proofline(?:\.(?:ya?ml|json|toml)|/)",
)

_IDENTITY = {
    "GIT_AUTHOR_NAME": "dev",
    "GIT_AUTHOR_EMAIL": "dev@users.noreply.github.com",
    "GIT_COMMITTER_NAME": "dev",
    "GIT_COMMITTER_EMAIL": "dev@users.noreply.github.com",
}

BASE_BRANCH = "main"


class MirrorError(RuntimeError):
    pass


@dataclass
class Mirror:
    path: Path
    base_commit: str
    head_commit: str
    head_branch: str


def _stripper(patterns: tuple[str, ...]):
    compiled = [re.compile(p) for p in patterns]
    return lambda path: any(rx.search(path) for rx in compiled)


_ISSUE_PREFIX = re.compile(
    r"^(?:(?:fixed|fixes|refs|closes|resolves)\s+#\d+(?:\s*,\s*#\d+)*(?:\s*,\s*)?)+\s*(?:--|:|-)\s*",
    re.I,
)
_DASHED_PREFIX = re.compile(r"^[^\n]*?(?:#\d+|CVE-\d+-\d+)[^\n]*?\s--\s+")
_PR_SUFFIX = re.compile(r"\s*\(#\d+\)\s*$")
_ISSUE_REF = re.compile(r"(?<![\w/])#\d+\b")
_TRAILER = re.compile(r"^[A-Za-z][A-Za-z-]*-by:.*$", re.M)
_MENTION = re.compile(r"(?<![\w`])@([A-Za-z0-9][A-Za-z0-9-]{0,38})\b")
_URL = re.compile(r"https?://\S+")


def scrub_message(title: str, body: str) -> tuple[str, str]:
    """The pull request text a reviewer sees.

    The original commit message is kept, minus three things:

    * issue and PR numbers, and URLs: upstream trackers are where the later bug
      reports live, so a reviewer with web access could follow a reference
      straight to the answer;
    * `Co-authored-by:` style trailers and "Thanks ..." credits: a replay must
      not attach real people to commits they never made;
    * @mentions: posting one on GitHub would notify a real account.
    """
    title = _DASHED_PREFIX.sub("", title.strip())
    title = _PR_SUFFIX.sub("", _ISSUE_PREFIX.sub("", title))
    title = " ".join(_ISSUE_REF.sub("", title).split()) or "Update"
    body = _TRAILER.sub("", body)
    body = "\n".join(
        ln for ln in body.splitlines() if not re.match(r"^\s*thanks?\b.*\bfor\b", ln, re.I)
    )
    body = _URL.sub("", body)
    body = _ISSUE_REF.sub("", body)
    body = _MENTION.sub(r"\1", body)
    body = re.sub(r"[ \t]+\n", "\n", body)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    return title, body


def head_branch_name(case: Case) -> str:
    """A branch name a developer might have chosen.

    Derived from the scrubbed title only: no benchmark vocabulary and no
    fragment of an upstream sha that could be looked up.
    """
    title, _ = scrub_message(case.title, case.body)
    words = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-").split("-")
    slug = "-".join(w for w in words if w and not w.isdigit())[:40].strip("-")
    return slug or "change"


def _objects_dir(repo: Path) -> str:
    out = gitio.git(repo, "rev-parse", "--git-path", "objects").strip()
    return str((Path(repo) / out).resolve())


def _stripped_tree(upstream: Path, dest: Path, rev: str, strip) -> str:
    """Write upstream's tree at `rev`, minus stripped paths, into `dest`'s object store.

    Pure plumbing: no working tree, so no line-ending conversion, no
    `export-ignore`, no file-mode drift. The blobs are upstream's blobs.
    """
    env = {
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": _objects_dir(upstream),
        "GIT_INDEX_FILE": str(dest / ".git" / "hindsight-index"),
    }
    tree = gitio.git(upstream, "rev-parse", f"{rev}^{{tree}}").strip()
    gitio.git(dest, "read-tree", tree, env=env, clean=True)
    doomed = [
        p
        for p in gitio.git(dest, "ls-files", "-z", env=env, clean=True).split("\0")
        if p and strip(p)
    ]
    if doomed:
        gitio.git(
            dest,
            "update-index",
            "--force-remove",
            "-z",
            "--stdin",
            env=env,
            clean=True,
            input="\0".join(doomed).encode() + b"\0",
        )
    out = gitio.git(dest, "write-tree", env=env, clean=True).strip()
    Path(env["GIT_INDEX_FILE"]).unlink(missing_ok=True)
    return out


def _commit_tree(
    upstream: Path, dest: Path, tree: str, message: str, when: str, parent: str | None
) -> str:
    # A tree with nothing stripped is byte-identical to upstream's, so git does
    # not write it again; it stays borrowed until the repack below copies it.
    env = dict(
        _IDENTITY,
        GIT_AUTHOR_DATE=when,
        GIT_COMMITTER_DATE=when,
        GIT_ALTERNATE_OBJECT_DIRECTORIES=_objects_dir(upstream),
    )
    args = ["commit-tree", tree] + (["-p", parent] if parent else [])
    return gitio.git(dest, *args, env=env, clean=True, input=message.encode()).strip()


def build_mirror(
    upstream: Path,
    case: Case,
    dest: Path,
    strip: tuple[str, ...] = DEFAULT_STRIP,
    checkout: bool = True,
) -> Mirror:
    """Create the two-commit mirror for `case` at `dest` and verify it."""
    for sha in (case.base_sha, case.head_sha):
        if not gitio.rev_parse(upstream, sha):
            raise MirrorError(f"{case.id}: {sha} is not in the upstream clone at {upstream}")
    upstream, dest = Path(upstream).resolve(), Path(dest).resolve()
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    should_strip = _stripper(strip)
    gitio.git(dest, "init", "--quiet", f"--initial-branch={BASE_BRANCH}", clean=True)

    base_tree = _stripped_tree(upstream, dest, case.base_sha, should_strip)
    head_tree = _stripped_tree(upstream, dest, case.head_sha, should_strip)
    base_commit = _commit_tree(
        upstream,
        dest,
        base_tree,
        "Initial import\n",
        gitio.commit_date(upstream, case.base_sha),
        None,
    )
    title, body = scrub_message(case.title, case.body)
    message = title + ("\n\n" + body if body else "") + "\n"
    head_commit = _commit_tree(
        upstream, dest, head_tree, message, gitio.commit_date(upstream, case.head_sha), base_commit
    )
    branch = head_branch_name(case)
    gitio.git(dest, "update-ref", f"refs/heads/{BASE_BRANCH}", base_commit, clean=True)
    gitio.git(dest, "update-ref", f"refs/heads/{branch}", head_commit, clean=True)

    # Copy every object the two commits need out of upstream, then cut the cord.
    borrow = {"GIT_ALTERNATE_OBJECT_DIRECTORIES": _objects_dir(upstream)}
    gitio.git(dest, "repack", "-a", "-d", "--quiet", env=borrow, clean=True)

    mirror = Mirror(dest, base_commit, head_commit, branch)
    verify_mirror(upstream, case, mirror, strip)
    if checkout:
        gitio.git(dest, "symbolic-ref", "HEAD", f"refs/heads/{branch}", clean=True)
        gitio.git(dest, "reset", "--hard", "--quiet", clean=True)
    return mirror


def verify_mirror(
    upstream: Path,
    case: Case,
    mirror: Mirror,
    strip: tuple[str, ...] = DEFAULT_STRIP,
) -> None:
    """Raise MirrorError unless the mirror is faithful and holds no future."""
    should_strip = _stripper(strip)

    def expected(rev: str) -> dict[str, tuple[str, str]]:
        return {p: v for p, v in gitio.tree_listing(upstream, rev).items() if not should_strip(p)}

    # Fidelity: content addressing makes this an exact comparison of every file.
    for label, rev, commit in (
        ("base", case.base_sha, mirror.base_commit),
        ("head", case.head_sha, mirror.head_commit),
    ):
        want, got = expected(rev), gitio.tree_listing(mirror.path, commit)
        if want != got:
            missing = sorted(set(want) - set(got))[:5]
            extra = sorted(set(got) - set(want))[:5]
            changed = sorted(p for p in set(want) & set(got) if want[p] != got[p])[:5]
            raise MirrorError(
                f"{case.id}: {label} tree differs from upstream "
                f"(missing={missing} extra={extra} changed={changed})"
            )

    # Self-contained: every object is local (this fails if any is still borrowed).
    gitio.git(mirror.path, "rev-list", "--objects", "--all", clean=True)

    # Isolation: exactly two commits are reachable from anything, and the head's
    # only ancestor is the base.
    everything = gitio.git(mirror.path, "rev-list", "--all").split()
    if sorted(everything) != sorted([mirror.base_commit, mirror.head_commit]):
        raise MirrorError(f"{case.id}: mirror holds {len(everything)} commits, expected 2")
    if gitio.parents(mirror.path, mirror.head_commit) != [mirror.base_commit]:
        raise MirrorError(f"{case.id}: head is not a direct child of base")
    if gitio.parents(mirror.path, mirror.base_commit):
        raise MirrorError(f"{case.id}: base has history")

    # The answer key must be absent: no upstream sha from the case may resolve.
    forbidden = [case.base_sha, case.head_sha]
    if case.evidence:
        forbidden.append(case.evidence.fix_sha)
    for sha in forbidden:
        if gitio.rev_parse(mirror.path, sha):
            raise MirrorError(f"{case.id}: upstream object {sha[:10]} is present in the mirror")

    # And no text in the reviewer's view may give the game away.
    message = gitio.git(mirror.path, "show", "-s", "--format=%B", mirror.head_commit)
    seen = f"{mirror.head_branch}\n{message}"
    for word in ("hindsight", "benchmark"):
        if word in seen.lower() and word not in f"{case.title}\n{case.body}".lower():
            raise MirrorError(f"{case.id}: the mirror mentions '{word}'")
    for sha in forbidden:
        if sha[:7] in seen:
            raise MirrorError(f"{case.id}: the mirror text contains an upstream sha")
    if _MENTION.search(message) or _ISSUE_REF.search(message) or _URL.search(message):
        raise MirrorError(f"{case.id}: the mirror text still holds a mention, issue ref or URL")


def mirror_diff(mirror: Mirror, context: int = 3) -> str:
    return gitio.unified_diff(mirror.path, mirror.base_commit, mirror.head_commit, context)
