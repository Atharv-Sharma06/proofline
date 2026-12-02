"""Replay cases as real pull requests and harvest what each product says.

Providers are measured on the surface their customers use: a GitHub App
reviewing a pull request, at default settings. Free tiers make that cost
nothing; the design below is about making it *fair*.

One owner (a free organisation) per provider
    Only that provider's app is installed there. A comment in that organisation
    can only have come from that provider, so attribution needs no list of bot
    account names, and no reviewer ever sees a competitor's comments.

One repository per (provider, case, trial)
    Two cases from the same upstream can be months apart; in a shared repository
    the later one would contain the earlier one's fix. A fresh repository per
    trial also means a reviewer never meets its own earlier review.

Same pull request, same hour
    Cases are opened provider-by-provider in shuffled order within each case, so
    no provider is systematically reviewed at a quieter time of day.

Everything is resumable: the plan is a file, and each step records itself.
"""

from __future__ import annotations

import hashlib
import json
import random
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .mirror import BASE_BRANCH, Mirror, scrub_message
from .model import Case, Finding, Review
from .reviewers import opaque_id
from .run import Mirrors, Run, upstream_name

IGNORED_AUTHORS = {"github-actions[bot]", "dependabot[bot]"}


@dataclass
class Provider:
    name: str
    owner: str  # GitHub organisation (or user) where only this app is installed
    owner_type: str = "org"  # "org" | "user"
    bots: list[str] = field(default_factory=list)  # optional allow-list of author logins
    trigger: str | None = None  # comment to post if the product only reviews on request
    notes: str = ""


@dataclass
class ReplayConfig:
    providers: list[Provider]
    visibility: str = "public"  # free tiers generally cover public repositories
    salt: str = ""  # makes repository names unguessable; keep it private
    trials: int = 1

    @staticmethod
    def load(path: Path) -> ReplayConfig:
        raw = json.loads(Path(path).read_text())
        providers = [Provider(**p) for p in raw.pop("providers")]
        return ReplayConfig(providers=providers, **raw)


class GhCli:
    """The real thing: GitHub's REST API through the `gh` command."""

    def api(
        self, method: str, path: str, fields: dict | None = None, paginate: bool = False
    ) -> Any:
        cmd = ["gh", "api", "--method", method, path, "-H", "Accept: application/vnd.github+json"]
        if paginate:
            cmd += ["--paginate", "--slurp"]
        proc = subprocess.run(
            cmd + (["--input", "-"] if fields is not None else []),
            input=json.dumps(fields) if fields is not None else None,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"gh api {method} {path}: {proc.stderr.strip()[:300]}")
        data = json.loads(proc.stdout) if proc.stdout.strip() else None
        if paginate and isinstance(data, list):
            return [item for page in data for item in (page if isinstance(page, list) else [page])]
        return data

    def push(self, mirror: Mirror, owner: str, repo: str) -> None:
        url = f"https://github.com/{owner}/{repo}.git"
        subprocess.run(
            [
                "git",
                "-C",
                str(mirror.path),
                "-c",
                "credential.helper=!gh auth git-credential",
                "push",
                "--quiet",
                url,
                f"{mirror.base_commit}:refs/heads/{BASE_BRANCH}",
                f"{mirror.head_commit}:refs/heads/{mirror.head_branch}",
            ],
            check=True,
            capture_output=True,
        )


def repo_name(case: Case, salt: str, provider: str, trial: int) -> str:
    """`<upstream>-<8 hex>`: looks like any fork, and cannot be mapped back to a case
    (or guessed in advance by a vendor) without the salt."""
    token = opaque_id(case, f"{salt}:{provider}:{trial}")[3:]
    return f"{upstream_name(case.repo)}-{token}"


def plan(cases: list[Case], cfg: ReplayConfig) -> list[dict]:
    """Every pull request to open, in the order to open it."""
    steps = []
    for trial in range(cfg.trials):
        for case in cases:
            providers = list(cfg.providers)
            seed = hashlib.sha256(f"{cfg.salt}:{case.id}:{trial}".encode()).hexdigest()
            random.Random(seed).shuffle(providers)
            for p in providers:
                steps.append(
                    {
                        "key": f"{p.name}|{case.id}|{trial}",
                        "provider": p.name,
                        "case": case.id,
                        "trial": trial,
                        "owner": p.owner,
                        "repo": repo_name(case, cfg.salt, p.name, trial),
                    }
                )
    return steps


def _state_path(run: Run) -> Path:
    return run.path / "github" / "state.json"


def load_state(run: Run) -> dict[str, dict]:
    path = _state_path(run)
    return json.loads(path.read_text()) if path.exists() else {}


def save_state(run: Run, state: dict[str, dict]) -> None:
    path = _state_path(run)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2) + "\n")


def replay(
    run: Run,
    cases: list[Case],
    cfg: ReplayConfig,
    mirrors: Mirrors,
    gh: Any = None,
    per_hour: int = 30,
    dry_run: bool = False,
    limit: int | None = None,
    log: Callable[[str], None] = print,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, dict]:
    """Open every planned pull request that is not open yet."""
    gh = gh or GhCli()
    state = load_state(run)
    case_map = {c.id: c for c in cases}
    providers = {p.name: p for p in cfg.providers}
    todo = [s for s in plan(cases, cfg) if state.get(s["key"], {}).get("pr") is None]
    if limit is not None:
        todo = todo[:limit]
    log(f"{len(todo)} pull request(s) to open, {len(state)} already recorded")
    for i, step in enumerate(todo):
        case, provider = case_map[step["case"]], providers[step["provider"]]
        title, body = scrub_message(case.title, case.body)
        where = f"{step['owner']}/{step['repo']}"
        if dry_run:
            log(f"  would open {where}: {title!r}")
            continue
        mirror = mirrors.get(case)
        entry = state.setdefault(step["key"], dict(step))
        if not entry.get("created"):
            create = (
                "/user/repos" if provider.owner_type == "user" else f"/orgs/{provider.owner}/repos"
            )
            gh.api(
                "POST",
                create,
                {
                    "name": step["repo"],
                    "private": cfg.visibility != "public",
                    "has_issues": False,
                    "has_wiki": False,
                    "has_projects": False,
                },
            )
            entry["created"] = True
            save_state(run, state)
        if not entry.get("pushed"):
            gh.push(mirror, step["owner"], step["repo"])
            entry["pushed"] = True
            save_state(run, state)
        pr = gh.api(
            "POST",
            f"/repos/{where}/pulls",
            {
                "title": title,
                "body": body,
                "head": mirror.head_branch,
                "base": BASE_BRANCH,
            },
        )
        entry.update(
            pr=pr["number"],
            url=pr.get("html_url"),
            opened_at=pr.get("created_at") or datetime.now(UTC).isoformat(timespec="seconds"),
        )
        if provider.trigger:
            gh.api(
                "POST", f"/repos/{where}/issues/{pr['number']}/comments", {"body": provider.trigger}
            )
        save_state(run, state)
        log(f"  opened {where}#{pr['number']}")
        if i + 1 < len(todo) and per_hour:
            sleep(3600 / per_hour)
    return state


def _when(stamp: str | None) -> datetime | None:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")) if stamp else None


def normalise(
    provider: Provider,
    case_id: str,
    trial: int,
    opened_at: str | None,
    pr_author: str | None,
    inline: list[dict],
    reviews: list[dict],
    issue_comments: list[dict],
) -> tuple[list[Finding], Review]:
    """GitHub's three comment streams -> ordered findings and one review record."""

    def ours(item: dict) -> bool:
        login = (item.get("user") or {}).get("login") or ""
        if login in IGNORED_AUTHORS:
            return False
        if provider.bots:
            return login in provider.bots
        return login != pr_author  # only one app is installed, so anyone else is the reviewer

    events: list[tuple[str, int, dict, str]] = []
    for c in inline:
        if ours(c) and not c.get("in_reply_to_id"):
            events.append((c.get("created_at") or "", c.get("id", 0), c, "inline"))
    for r in reviews:
        if ours(r):
            events.append((r.get("submitted_at") or "", r.get("id", 0), r, "review"))
    for c in issue_comments:
        if ours(c) and (c.get("body") or "").strip() != (provider.trigger or "\0"):
            events.append((c.get("created_at") or "", c.get("id", 0), c, "issue"))
    events.sort(key=lambda e: (e[0], e[1]))

    findings: list[Finding] = []
    for stamp, _id, item, kind in events:
        body = (item.get("body") or "").strip()
        if not body:
            continue  # an approval or a bare "commented" review says nothing
        if kind == "inline":
            # A comment on a deleted line has no position in the head version.
            line = item.get("line") or item.get("original_line")
            if item.get("side") == "LEFT":
                line = None
            findings.append(
                Finding(
                    provider.name,
                    case_id,
                    trial,
                    len(findings),
                    body,
                    item.get("path"),
                    line,
                    "inline",
                    stamp,
                )
            )
        else:
            findings.append(
                Finding(
                    provider.name, case_id, trial, len(findings), body, None, None, "summary", stamp
                )
            )

    first = min((e[0] for e in events if e[0]), default=None)
    latency = None
    if first and opened_at:
        latency = max(0.0, (_when(first) - _when(opened_at)).total_seconds())
    status = "reviewed" if events else "no_response"
    return findings, Review(provider.name, case_id, trial, status, len(findings), latency)


def collect(
    run: Run,
    cfg: ReplayConfig,
    gh: Any = None,
    log: Callable[[str], None] = print,
) -> None:
    """Fetch every review, keep the raw payloads, and write normalised findings."""
    gh = gh or GhCli()
    state = load_state(run)
    for provider in cfg.providers:
        findings: list[Finding] = []
        reviews: list[Review] = []
        for _key, entry in sorted(state.items()):
            if entry["provider"] != provider.name or entry.get("pr") is None:
                continue
            base = f"/repos/{entry['owner']}/{entry['repo']}"
            pr = gh.api("GET", f"{base}/pulls/{entry['pr']}")
            raw = {
                "pull": pr,
                "inline": gh.api("GET", f"{base}/pulls/{entry['pr']}/comments", paginate=True)
                or [],
                "reviews": gh.api("GET", f"{base}/pulls/{entry['pr']}/reviews", paginate=True)
                or [],
                "issue": gh.api("GET", f"{base}/issues/{entry['pr']}/comments", paginate=True)
                or [],
            }
            raw_path = (
                run.path
                / "github"
                / "raw"
                / provider.name
                / f"{entry['case']}-{entry['trial']}.json"
            )
            raw_path.parent.mkdir(parents=True, exist_ok=True)
            raw_path.write_text(json.dumps(raw, indent=1))
            found, review = normalise(
                provider,
                entry["case"],
                entry["trial"],
                (pr or {}).get("created_at") or entry.get("opened_at"),
                ((pr or {}).get("user") or {}).get("login"),
                raw["inline"],
                raw["reviews"],
                raw["issue"],
            )
            findings.extend(found)
            reviews.append(review)
        run.write_provider(
            provider.name,
            findings,
            reviews,
            {
                "kind": "product",
                "surface": "GitHub App on a pull request, default settings",
                "owner": provider.owner,
                "trials": cfg.trials,
                "collected": datetime.now(UTC).isoformat(timespec="seconds"),
                "notes": provider.notes,
            },
        )
        silent = sum(r.status != "reviewed" for r in reviews)
        log(
            f"  {provider.name:<14} {len(findings):>4} comments on {len(reviews)} pull requests"
            + (f" ({silent} without a response)" if silent else "")
        )


def archive(run: Run, gh: Any = None, log: Callable[[str], None] = print) -> None:
    """Archive every mirror repository once a run has been collected."""
    gh = gh or GhCli()
    for entry in load_state(run).values():
        if entry.get("created"):
            gh.api("PATCH", f"/repos/{entry['owner']}/{entry['repo']}", {"archived": True})
            log(f"  archived {entry['owner']}/{entry['repo']}")
