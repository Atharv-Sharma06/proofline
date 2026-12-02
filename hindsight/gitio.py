"""Thin, explicit wrappers around the git CLI. No shell, no global config."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

# Mirrors must be byte-for-byte reproducible, so nothing from the machine's git
# configuration or clock may leak into the commits we create.
_CLEAN_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
    "LC_ALL": "C",
}


class GitError(RuntimeError):
    pass


def git(
    repo: Path | str,
    *args: str,
    env: dict[str, str] | None = None,
    check: bool = True,
    input: bytes | None = None,
    clean: bool = False,
) -> str:
    """Run `git -C repo args...` and return stdout as text.

    `clean=True` isolates the call from user-level git configuration, which is
    what we want when *writing* commits. Reads use the ambient configuration so
    that credentials and proxies keep working.
    """
    full_env = dict(os.environ)
    if clean:
        full_env.update(_CLEAN_ENV)
    if env:
        full_env.update(env)
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        input=input,
        capture_output=True,
        env=full_env,
    )
    if check and proc.returncode != 0:
        raise GitError(
            f"git {' '.join(args)} failed ({proc.returncode}): "
            f"{proc.stderr.decode(errors='replace').strip()}"
        )
    return proc.stdout.decode(errors="replace")


def rev_parse(repo: Path | str, rev: str) -> str | None:
    out = git(repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}", check=False).strip()
    return out or None


def parents(repo: Path | str, sha: str) -> list[str]:
    return git(repo, "rev-list", "--parents", "-n", "1", sha).split()[1:]


def commit_date(repo: Path | str, sha: str) -> str:
    """Committer date as an ISO-8601 string."""
    return git(repo, "show", "-s", "--format=%cI", sha).strip()


def commit_message(repo: Path | str, sha: str) -> tuple[str, str]:
    subject = git(repo, "show", "-s", "--format=%s", sha).strip()
    body = git(repo, "show", "-s", "--format=%b", sha).strip()
    return subject, body


def tree_listing(repo: Path | str, rev: str) -> dict[str, tuple[str, str]]:
    """Map path -> (mode, blob sha) for every file in the tree at `rev`."""
    out = git(repo, "ls-tree", "-r", "-z", rev)
    listing: dict[str, tuple[str, str]] = {}
    for entry in out.split("\0"):
        if not entry:
            continue
        meta, path = entry.split("\t", 1)
        mode, _type, sha = meta.split()
        listing[path] = (mode, sha)
    return listing


def unified_diff(repo: Path | str, base: str, head: str, context: int = 3) -> str:
    return git(
        repo, "diff", "--no-color", "--no-ext-diff", "--no-renames", f"-U{context}", base, head
    )
