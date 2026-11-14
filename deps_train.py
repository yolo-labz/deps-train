#!/usr/bin/env python3
"""deps-train: one stateless pass over an org's open Dependabot pull requests.

Merges what is safe, nudges what is merely stale, and holds what needs judgement:

  merge     dependabot-authored end to end, minor or patch, mergeStateStatus CLEAN
  rebase    BEHIND, or red while behind its base (re-test on current main, at most 3 nudges per PR)
  recreate  DIRTY, or a rebase request Dependabot ignored for 45 minutes
  rerun     a check was cancelled and nothing is red (at most 3 attempts per run)
  wait      CI or Dependabot is working on it
  hold      major or unparseable bump, a Docker minor, red on a fresh base, foreign commits, draft, stuck

At most one nudge per repo per pass, and none while that repo has a PR in flight: every nudge starts
a full CI run, and with a strict ruleset each merge invalidates the other PRs anyway.
Every pass is idempotent. Run it on a timer and a repo drains over a few ticks.
Every decision of a real pass is appended to decisions.jsonl in the state directory, with its reason
and the head commit it was made on.

Cost: the whole org is read with one GraphQL search, about 4 points per 25 open PRs, out of the 5000
points an hour that everything on the same token shares. Everything it changes goes through REST,
which has its own budget. Listing each repo with `gh pr list --json statusCheckRollup,commits` costs
about 31 points per repo. Six such passes in ten minutes emptied a shared budget once, which is
why this is one query.

Needs `gh` and a token with `repo` scope (GH_TOKEN, GITHUB_TOKEN, or github.com in ~/.git-credentials).
No `workflow` scope is needed: a head authored only by dependabot[bot] merges without it, which is why
foreign commits are a hold and `gh pr update-branch` is never used.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

ORDER = {"patch": 0, "minor": 1, "major": 2, "unknown": 3}
BOT_LOGINS = {"dependabot[bot]", "app/dependabot", "dependabot"}
MAX_NUDGES = 3  # rebase/recreate comments per PR per week, and run attempts per cancelled run
NUDGE_WINDOW_MIN = 7 * 24 * 60
LOW_BUDGET = 500  # GraphQL points left below which a looping drain stops and leaves the rest to people
REBASE_PATIENCE_MIN = 45
RECREATE_PATIENCE_MIN = 120

_VERSION = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?")
_HEX = re.compile(r"[0-9a-f]{7,40}")
_SINGLE = re.compile(r"[Bb]ump (\S+) from (\S+) to (\S+)")
_GROUP_N = re.compile(r"with (\d+) updates?\b")
_BODY_LINE = re.compile(r"Updates `([^`]+)` from (\S+) to (\S+)")
_BODY_BUMPS = re.compile(r"^Bumps \[([^\]]+)\]\([^)]*\) from (\S+) to (\S+)", re.MULTILINE)
_BODY_ROW = re.compile(r"\|\s*\[([^\]]+)\]\([^)]*\)\s*\|\s*`([^`]+)`\s*\|\s*`([^`]+)`\s*\|")
_COMMAND = re.compile(r"^\s*@dependabot (rebase|recreate)\b")
_RUN_ID = re.compile(r"/actions/runs/(\d+)")


# ── pure policy ────────────────────────────────────────────────────────────────────────────────


def bump_kind(old: str, new: str) -> str:
    """patch | minor | major | unknown. A 0.x minor is major: semver lets it break."""
    old, new = old.strip().rstrip("."), new.strip().rstrip(".")
    if _HEX.fullmatch(old) or _HEX.fullmatch(new):
        return "unknown"  # sha-to-sha bump: no version to compare
    a, b = _VERSION.match(old), _VERSION.match(new)
    if not a or not b:
        return "unknown"
    va = [int(x or 0) for x in a.groups()]
    vb = [int(x or 0) for x in b.groups()]
    if va[0] != vb[0] or (va[0] == 0 and va[1] != vb[1]):
        return "major"
    return "minor" if va[1] != vb[1] else "patch"


def parse_updates(title: str, body: str) -> list[tuple[str, str, str]] | None:
    """[(package, old, new)], or None when the PR does not say what it bumps."""
    group = _GROUP_N.search(title or "")
    if group:
        # Dependabot truncates the per-package "Updates" lines of a long body but keeps the
        # table, so read both and count each package once.
        by_package: dict[str, tuple[str, str, str]] = {}
        for update in _BODY_LINE.findall(body or "") + _BODY_ROW.findall(body or ""):
            by_package.setdefault(update[0], update)
        unique = list(by_package.values())
        return unique if len(unique) >= int(group.group(1)) else None  # truncated body: do not guess
    single = _SINGLE.search(title or "") or _BODY_BUMPS.search(
        body or ""
    )  # "bump toml to 1.1.8" names the old version only in the body
    return [single.groups()] if single else None


def classify_bump(title: str, body: str, own_org: str = "") -> tuple[str, str]:
    updates = parse_updates(title, body)
    if not updates:
        return "unknown", "cannot read the versions from the PR"

    def kind(u: tuple[str, str, str]) -> str:
        # The org's own action pinned by commit has no version to compare, and its code was reviewed
        # where it merged. Without this every consumer repo holds one such PR each week.
        if own_org and u[0].startswith(own_org + "/") and _HEX.fullmatch(u[1]) and _HEX.fullmatch(u[2]):
            return "minor"
        return bump_kind(u[1], u[2])

    worst = max(updates, key=lambda u: ORDER[kind(u)])
    return kind(worst), f"{worst[0]} {worst[1][:12]} → {worst[2][:12]}"


def is_dependabot(author: dict) -> bool:
    return (author.get("login") or "") in BOT_LOGINS or "dependabot[bot]@" in (author.get("email") or "")


def check_states(rollup: list[dict] | None) -> dict[str, list[str]]:
    """Latest result per check name → {'failed': [...], 'cancelled': [...], 'pending': [...], 'ok': [...]}."""
    latest: dict[tuple, tuple[str, str, str]] = {}
    for c in rollup or []:
        if c.get("__typename") == "StatusContext":
            key, name = ("status", c.get("context")), c.get("context") or "?"
            state = {"SUCCESS": "ok", "PENDING": "pending", "EXPECTED": "pending"}.get(c.get("state") or "", "failed")
        else:
            key, name = (
                (c.get("workflowName") or "", c.get("name")),
                c.get("name") or "?",
            )
            if c.get("status") != "COMPLETED":
                state = "pending"
            else:
                conclusion = c.get("conclusion") or ""
                state = (
                    "ok"
                    if conclusion in ("SUCCESS", "NEUTRAL", "SKIPPED")
                    else "cancelled"
                    if conclusion in ("CANCELLED", "STALE", "STARTUP_FAILURE")
                    else "failed"
                )
        when = c.get("startedAt") or c.get("createdAt") or ""
        if key not in latest or when >= latest[key][0]:
            latest[key] = (when, state, name)
    out: dict[str, list[str]] = {"failed": [], "cancelled": [], "pending": [], "ok": []}
    for _, state, name in sorted(latest.values()):
        out[state].append(name)
    return out


def minutes_since(iso: str, now: dt.datetime) -> float:
    return (now - dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))).total_seconds() / 60


def decide(
    pr: dict,
    commands: list[dict],
    behind: bool,
    now: dt.datetime,
    allow_major: bool = False,
    own_org: str = "",
) -> tuple[str, str]:
    """(verb, reason) for one PR. Pure: `commands` are the @dependabot comments, `behind` is base drift."""
    if pr.get("isDraft"):
        return "hold", "draft"
    if pr.get("opened_by", "dependabot") not in BOT_LOGINS:
        return "hold", f"opened by {pr.get('opened_by') or '?'}, not Dependabot"
    if pr.get("commit_count", 0) > len(pr.get("commits") or []):
        return (
            "hold",
            f"{pr['commit_count']} commits: too many to be a plain Dependabot head",
        )
    foreign = sorted(
        {
            a.get("login") or a.get("name") or "?"
            for c in pr.get("commits") or []
            for a in (c.get("authors") or [{}])
            if not is_dependabot(a)
        }
    )
    if foreign:
        return "hold", "foreign commits by " + ", ".join(foreign)
    kind, detail = classify_bump(pr.get("title") or "", pr.get("body") or "", own_org)
    if kind == "unknown" or (kind == "major" and not allow_major):
        return "hold", f"{kind}: {detail}"
    if kind == "minor" and (pr.get("headRefName") or "").startswith("dependabot/docker/") and not allow_major:
        # `python:3.12-slim → 3.15-slim` is a semver minor and a new interpreter. A green image build
        # says nothing about the test suite, which runs on whatever the CI matrix names.
        return (
            "hold",
            f"Docker minor: {detail} moves the runtime; check that CI tests on it",
        )

    head_date = max((c.get("committedDate") or "" for c in pr.get("commits") or []), default="")
    outstanding = [c for c in commands if c["created_at"] > head_date]  # asked, and the head has not moved since
    commands = [c for c in commands if minutes_since(c["created_at"], now) < NUDGE_WINDOW_MIN]
    state = pr.get("mergeStateStatus") or "UNKNOWN"
    cs = check_states(pr.get("statusCheckRollup"))

    def nudge(verb: str, why: str) -> tuple[str, str]:
        if outstanding:
            last = outstanding[-1]
            age = minutes_since(last["created_at"], now)
            if last["verb"] == "rebase" and age > REBASE_PATIENCE_MIN and len(commands) < MAX_NUDGES:
                return "recreate", f"rebase request ignored for {age:.0f} min"
            if age > RECREATE_PATIENCE_MIN:
                return (
                    "hold",
                    f"Dependabot has not acted on `{last['verb']}` for {age:.0f} min",
                )
            return "wait", f"@dependabot {last['verb']} requested {age:.0f} min ago"
        if len(commands) >= MAX_NUDGES:
            return "hold", f"{why}; already nudged {len(commands)} times"
        return verb, why

    if state in ("CLEAN", "HAS_HOOKS"):
        return "merge", f"{kind}: {detail}"
    if state == "DIRTY":
        return nudge("recreate", "conflicts with its base")
    if state == "BEHIND":
        return nudge("rebase", "behind its base (strict ruleset)")
    if state == "UNKNOWN":
        return "wait", "GitHub is still computing mergeability"
    if state in ("BLOCKED", "UNSTABLE"):
        if cs["failed"]:
            if behind:
                return nudge("rebase", "red while behind its base: " + ", ".join(cs["failed"]))
            return "hold", "red on a current base: " + ", ".join(cs["failed"])
        if cs["pending"]:
            return "wait", f"{len(cs['pending'])} check(s) running"
        if cs["cancelled"]:
            return "rerun", "cancelled: " + ", ".join(cs["cancelled"])
        if state == "UNSTABLE":
            return "hold", "non-required check not green, none reported red"
        return (
            "hold",
            "blocked with every reported check green: a required check never reported, or a review is required",
        )
    return "hold", f"merge state {state}"


# ── GitHub I/O ─────────────────────────────────────────────────────────────────────────────────


def ensure_token() -> None:
    if os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"):
        return
    creds = Path.home() / ".git-credentials"
    if creds.is_file():
        for line in creds.read_text().splitlines():
            m = re.match(r"https://[^:]+:([^@]+)@github\.com", line)
            if m:
                os.environ["GH_TOKEN"] = m.group(1)
                return


def gh(*args: str, check: bool = True) -> str:
    p = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=90, check=False)
    if check and p.returncode != 0:
        raise RuntimeError(
            f"gh {' '.join(args[:4])}…: {p.stderr.strip().splitlines()[-1] if p.stderr.strip() else p.returncode}"
        )
    return p.stdout if p.returncode == 0 else ""


def gh_try(*args: str) -> tuple[bool, str]:
    p = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=90, check=False)
    text = (p.stdout if p.returncode == 0 else p.stderr).strip()
    return p.returncode == 0, text


QUERY = """
query($q: String!, $after: String) {
  rateLimit { cost remaining resetAt }
  search(query: $q, type: ISSUE, first: 25, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes {
      ... on PullRequest {
        number title body state isDraft mergeStateStatus headRefOid headRefName baseRefName url
        repository { nameWithOwner }
        author { login }
        commits(first: 10) {
          totalCount
          nodes { commit { committedDate authors(first: 2) { nodes { name email user { login } } } } }
        }
        comments(last: 15) { nodes { body createdAt } }
        tip: commits(last: 1) { nodes { commit { statusCheckRollup { contexts(first: 80) { nodes {
          __typename
          ... on CheckRun { name status conclusion startedAt detailsUrl checkSuite { workflowRun { workflow { name } } } }
          ... on StatusContext { context state createdAt }
        } } } } } }
      }
    }
  }
}
"""


def normalise(n: dict) -> dict:
    """A GraphQL PullRequest node → the flat shape `decide` reads."""
    commits = n.get("commits") or {}
    tip = ((n.get("tip") or {}).get("nodes") or [{}])[0].get("commit") or {}
    checks = []
    for c in ((tip.get("statusCheckRollup") or {}).get("contexts") or {}).get("nodes") or []:
        workflow = ((c.get("checkSuite") or {}).get("workflowRun") or {}).get("workflow") or {}
        checks.append({**c, "workflowName": workflow.get("name") or ""})
    return {
        "repo": n["repository"]["nameWithOwner"],
        **{
            k: n.get(k)
            for k in (
                "number",
                "title",
                "body",
                "isDraft",
                "mergeStateStatus",
                "headRefOid",
                "headRefName",
                "baseRefName",
                "url",
            )
        },
        "opened_by": (n.get("author") or {}).get("login") or "",
        "commit_count": commits.get("totalCount") or 0,
        "commits": [
            {
                "committedDate": c["commit"]["committedDate"],
                "authors": [
                    {
                        "login": (a.get("user") or {}).get("login") or a.get("name") or "",
                        "email": a.get("email") or "",
                    }
                    for a in c["commit"]["authors"]["nodes"]
                ],
            }
            for c in commits.get("nodes") or []
        ],
        "statusCheckRollup": checks,
        "commands": [
            {"verb": m.group(1), "created_at": c["createdAt"]}
            for c in (n.get("comments") or {}).get("nodes") or []
            if (m := _COMMAND.match(c.get("body") or ""))
        ],
    }


def fetch_open(org: str) -> tuple[list[dict], dict]:
    """Every open Dependabot PR in the org, plus the GraphQL budget after reading them."""
    prs: list[dict] = []
    after, cost = "", 0
    while True:
        args = [
            "api",
            "graphql",
            "-f",
            f"query={QUERY}",
            "-f",
            f"q=org:{org} is:pr is:open author:app/dependabot archived:false",
        ]
        data = json.loads(gh(*args, *(["-f", f"after={after}"] if after else [])))["data"]
        cost += data["rateLimit"]["cost"]
        prs += [
            normalise(n) for n in data["search"]["nodes"] if n and n.get("state") == "OPEN"
        ]  # the index can trail a merge
        if not data["search"]["pageInfo"]["hasNextPage"]:
            return prs, {**data["rateLimit"], "cost": cost}
        after = data["search"]["pageInfo"]["endCursor"]


def is_behind(pr: dict) -> bool:
    raw = gh(
        "api",
        f"repos/{pr['repo']}/compare/{pr['baseRefName']}...{pr['headRefOid']}",
        "--jq",
        ".behind_by",
        check=False,
    )
    return raw.strip().isdigit() and int(raw) > 0


def merge(pr: dict) -> tuple[bool, str]:
    repo, n = pr["repo"], pr["number"]
    ok, text = gh_try(
        "api",
        "-X",
        "PUT",
        f"repos/{repo}/pulls/{n}/merge",
        "-f",
        "merge_method=squash",
        "-f",
        f"sha={pr['headRefOid']}",
    )
    state: dict = {}
    for _ in range(3 if ok else 1):  # the read can trail a successful merge by a moment
        state = json.loads(
            gh(
                "api",
                f"repos/{repo}/pulls/{n}",
                "--jq",
                "{merged,merge_commit_sha}",
                check=False,
            )
            or "{}"
        )
        if state.get("merged"):
            break
        time.sleep(2 if ok else 0)
    if not state.get("merged"):
        return False, " ".join(text.split())[:300] or "merge refused"
    # merged is confirmed above; only now remove the branch (a refused merge must never lose the head)
    gh_try("api", "-X", "DELETE", f"repos/{repo}/git/refs/heads/{pr['headRefName']}")
    return True, state["merge_commit_sha"][:10]


def rerun_cancelled(pr: dict) -> tuple[bool, str]:
    repo = pr["repo"]
    still_cancelled = set(check_states(pr.get("statusCheckRollup"))["cancelled"])
    run_ids = sorted(
        {
            m.group(1)
            for c in pr.get("statusCheckRollup") or []
            if c.get("name") in still_cancelled
            and (c.get("conclusion") or "") in ("CANCELLED", "STALE", "STARTUP_FAILURE")
            and (m := _RUN_ID.search(c.get("detailsUrl") or ""))
        }
    )
    done, refused = [], []
    for rid in run_ids:
        attempt = gh(
            "api",
            f"repos/{repo}/actions/runs/{rid}",
            "--jq",
            ".run_attempt",
            check=False,
        ).strip()
        if attempt.isdigit() and int(attempt) >= MAX_NUDGES:
            refused.append(f"{rid} already at attempt {attempt}")
            continue
        ok, text = gh_try("api", "-X", "POST", f"repos/{repo}/actions/runs/{rid}/rerun-failed-jobs")
        (done if ok else refused).append(rid if ok else f"{rid}: {text.splitlines()[-1][:120] if text else 'refused'}")
    if done:
        return True, "re-ran " + ", ".join(done)
    return False, "; ".join(refused) or "no workflow run behind the cancelled check"


def comment(pr: dict, verb: str) -> tuple[bool, str]:
    ok, text = gh_try(
        "api",
        "-X",
        "POST",
        f"repos/{pr['repo']}/issues/{pr['number']}/comments",
        "-f",
        f"body=@dependabot {verb}",
    )
    return ok, "" if ok else " ".join(text.split())[:200] or "comment refused"


# ── one pass ───────────────────────────────────────────────────────────────────────────────────


def run_pass(args: argparse.Namespace) -> tuple[list[dict], dict]:
    now = dt.datetime.now(dt.timezone.utc)

    def full(r: str) -> str:
        return r if "/" in r else f"{args.org}/{r}"

    only, skip_repos, skip_prs = (
        {full(r) for r in args.repo},
        {full(r) for r in args.exclude_repo},
        set(args.exclude_pr),
    )
    prs, budget = fetch_open(args.org)
    if any(p["mergeStateStatus"] == "UNKNOWN" for p in prs):  # GitHub computes mergeability on the first ask
        time.sleep(6)
        prs, again = fetch_open(args.org)
        budget = {**again, "cost": budget["cost"] + again["cost"]}
    by_repo: dict[str, list[dict]] = {}
    for pr in sorted(prs, key=lambda p: (p["repo"], p["number"])):
        if (
            (only and pr["repo"] not in only)
            or pr["repo"] in skip_repos
            or f"{pr['repo'].split('/')[-1]}#{pr['number']}" in skip_prs
        ):
            continue
        by_repo.setdefault(pr["repo"], []).append(pr)

    rows: list[dict] = []
    for repo, repo_prs in by_repo.items():
        plans = []
        for pr in repo_prs:
            try:
                red = (
                    pr["mergeStateStatus"] in ("BLOCKED", "UNSTABLE")
                    and check_states(pr["statusCheckRollup"])["failed"]
                )
                verb, reason = decide(
                    pr,
                    pr["commands"],
                    bool(red) and is_behind(pr),
                    now,
                    args.allow_major,
                    args.org,
                )
            except (RuntimeError, subprocess.TimeoutExpired) as e:
                verb, reason = "error", str(e)
            plans.append((pr, verb, reason))

        made = [
            {
                "repo": repo,
                "pr": pr["number"],
                "verb": verb,
                "reason": reason,
                "title": pr["title"],
                "url": pr["url"],
                "head": pr["headRefOid"],
            }
            for pr, verb, reason in plans
        ]
        if not args.dry_run:
            for (pr, verb, reason), row in zip(plans, made, strict=True):  # merges first: a nudge must see the new base
                if verb == "merge":
                    try:
                        ok, text = merge(pr)
                    except (RuntimeError, subprocess.TimeoutExpired) as e:
                        ok, text = False, str(e)
                    row["verb"], row["reason"] = (
                        ("merged", f"{text} · {reason}") if ok else ("queue", f"merge refused: {text}")
                    )
        in_flight = any(v == "wait" for _, v, _ in plans)
        nudged = False
        for (pr, verb, reason), row in zip(plans, made, strict=True):
            if verb not in ("rebase", "recreate", "rerun"):
                continue
            if in_flight or nudged:
                row["verb"], row["reason"] = (
                    "queue",
                    f"{verb} deferred, one PR at a time per repo ({reason})",
                )
            elif not args.dry_run:
                try:
                    ok, text = rerun_cancelled(pr) if verb == "rerun" else comment(pr, verb)
                except (RuntimeError, subprocess.TimeoutExpired) as e:
                    ok, text = False, str(e)
                nudged = nudged or ok
                if verb == "rerun":
                    row["reason"] = f"{text} ({reason})"
                if not ok:
                    row["verb"], row["reason"] = (
                        ("hold" if verb == "rerun" else "error"),
                        (row["reason"] if verb == "rerun" else text),
                    )
            else:
                nudged = True  # a dry run shows the same one-at-a-time plan a real pass would follow
        for row in made:  # per repo, as soon as it is final: a killed pass still leaves its record
            print(render_row(row), flush=True)
        rows += made
    return rows, budget


def render_row(r: dict) -> str:
    where = f"{r['repo'].split('/')[-1]}#{r['pr']}" if r["pr"] else r["repo"]
    return f"{r['verb']:<8} {where:<32} {r['reason']}"


def summary(rows: list[dict]) -> str:
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["verb"]] = counts.get(r["verb"], 0) + 1
    return "total: " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "no open Dependabot PRs")


def record(rows: list[dict], state_dir: Path) -> None:
    """Append every decision of a pass to decisions.jsonl: what, why, and the head commit it was made on."""
    state_dir.mkdir(parents=True, exist_ok=True)
    at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    with (state_dir / "decisions.jsonl").open("a", encoding="utf-8") as log:
        for r in rows:
            log.write(json.dumps({"at": at, **r}, ensure_ascii=False) + "\n")


def notify_if_changed(rows: list[dict], cmd: str, state_dir: Path) -> bool:
    """One notice per distinct hold list: a hold that is already known stays quiet. False = not delivered."""
    holds = sorted(
        f"{r['repo'].split('/')[-1]}#{r['pr']} ({r['reason']})" for r in rows if r["verb"] in ("hold", "error")
    )
    digest = hashlib.sha256("\n".join(holds).encode()).hexdigest()
    marker = state_dir / "notified.sha256"
    if (marker.read_text().strip() if marker.is_file() else hashlib.sha256(b"").hexdigest()) == digest:
        return True
    text = (
        f"deps-train: {len(holds)} Dependabot PR(s) need a decision: " + "; ".join(holds)
        if holds
        else "deps-train: nothing held any more"
    )
    try:
        delivered = subprocess.run([*shlex.split(cmd), text[:1800]], timeout=120, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        delivered = False
    if delivered:
        marker.write_text(digest + "\n")  # only a delivered notice is remembered, so a failed one is retried
    return delivered


def self_test() -> int:
    k = bump_kind
    assert (k("2.22.3", "2.22.4"), k("2.4.4", "2.5.0"), k("4.2.2", "7.0.1")) == (
        "patch",
        "minor",
        "major",
    )
    assert (
        k("v3", "v4"),
        k("0.17.3", "0.17.4"),
        k("0.19.1", "0.20.0"),
        k("1.1.408", "1.1.414"),
    ) == ("major", "patch", "major", "patch")
    assert k("3f4a9b2c1d", "9e8d7c6b5a") == "unknown" and k("latest", "1.2.3") == "unknown"
    t = "chore(deps): bump step-security/harden-runner from 2.22.3 to 2.22.4"
    assert classify_bump(t, "")[0] == "patch"
    assert (
        classify_bump(
            "chore(deps): bump aislop from 0.19.1 to 0.20.0 in /code-slop-gate in the npm group",
            "",
        )[0]
        == "major"
    )
    g = "chore(deps): bump the github-actions group with 2 updates"
    body = "Updates `actions/checkout` from 4.2.2 to 4.3.0\n…\nUpdates `actions/cache` from 4.0.0 to 5.0.0\n"
    assert classify_bump(g, body) == ("major", "actions/cache 4.0.0 → 5.0.0")
    assert classify_bump(g, "Updates `actions/checkout` from 4.2.2 to 4.3.0")[0] == "unknown"  # says 2, shows 1
    toml_body = "Bumps [toml](https://x) from 1.1.3+spec-1.1.0 to 1.1.8+spec-1.1.0."
    assert classify_bump("fix(deps): bump toml to 1.1.8+spec-1.1.0 in /bridge", toml_body)[0] == "patch"
    pin = "chore(deps): bump acme/quality-gates from 6a3b407c8de40e0be9fc470ee832af82531b39b2 to df3168712564e6682133e45352ce81fd6ec62a67"
    assert (
        classify_bump(pin, "")[0],
        classify_bump(pin, "", "acme")[0],
        classify_bump(pin, "", "other")[0],
    ) == ("unknown", "minor", "unknown")
    table = "| [a/b](https://x) | `1.2.3` | `1.2.4` |\n| [c/d](https://y) | `2.0.0` | `2.1.0` |"
    assert classify_bump(g, table)[0] == "minor"
    truncated = "Updates `a/b` from 1.2.3 to 1.2.4\n" + table  # second line lost
    assert classify_bump(g, truncated)[0] == "minor"

    now = dt.datetime(2026, 11, 11, 12, 0, tzinfo=dt.timezone.utc)
    bot = {"login": "dependabot[bot]"}
    ok = {
        "__typename": "CheckRun",
        "name": "ci",
        "workflowName": "CI",
        "status": "COMPLETED",
        "conclusion": "SUCCESS",
        "startedAt": "2026-11-09T10:00:00Z",
    }
    red, gone = dict(ok, conclusion="FAILURE"), dict(ok, conclusion="CANCELLED")

    def pr(state, title=t, checks=(ok,), authors=(bot,), **kw):
        return {
            "title": title,
            "body": "",
            "mergeStateStatus": state,
            "statusCheckRollup": list(checks),
            "commits": [{"committedDate": "2026-11-09T09:00:00Z", "authors": list(authors)}],
            **kw,
        }

    def d(p: dict, commands: tuple = (), behind: bool = False) -> str:
        return decide(p, list(commands), behind, now)[0]

    def asked(verb: str, at: str) -> dict:
        return {"verb": verb, "created_at": at}

    assert d(pr("CLEAN")) == "merge"
    assert d(pr("CLEAN", title="bump actions/checkout from 4.2.2 to 7.0.1")) == "hold"
    assert (
        decide(
            pr("CLEAN", title="bump actions/checkout from 4.2.2 to 7.0.1"),
            [],
            False,
            now,
            allow_major=True,
        )[0]
        == "merge"
    )
    assert d(pr("CLEAN", authors=(bot, {"login": "octocat"}))) == "hold"
    image = {"headRefName": "dependabot/docker/minor-and-patch-5e9a996020"}
    assert (
        d(
            pr(
                "CLEAN",
                title="bump python from 3.12-slim to 3.15-slim in the minor-and-patch group",
                **image,
            )
        )
        == "hold"
    )
    assert d(pr("CLEAN", title="bump python from 3.12.4-slim to 3.12.9-slim", **image)) == "merge"
    assert d(pr("CLEAN", isDraft=True)) == "hold"
    assert d(pr("BEHIND")) == "rebase"
    assert d(pr("BEHIND"), [asked("rebase", "2026-11-11T11:50:00Z")]) == "wait"
    assert d(pr("BEHIND"), [asked("rebase", "2026-11-11T10:00:00Z")]) == "recreate"
    assert d(pr("BEHIND"), [asked("recreate", "2026-11-11T09:00:00Z")]) == "hold"
    assert d(pr("BEHIND"), [asked("rebase", "2026-11-08T00:00:00Z")]) == "rebase"  # answered: the head moved after it
    assert d(pr("BEHIND"), [asked("rebase", f"2026-11-0{i}T00:00:00Z") for i in (6, 7, 8)]) == "hold"
    assert d(pr("DIRTY")) == "recreate"
    assert d(pr("BLOCKED", checks=(red,))) == "hold"
    assert d(pr("BLOCKED", checks=(red,)), behind=True) == "rebase"
    assert d(pr("BLOCKED", checks=(gone,))) == "rerun"
    assert (
        d(pr("BLOCKED", checks=(gone, dict(ok, startedAt="2026-11-09T11:00:00Z")))) == "hold"
    )  # superseded cancel; block is elsewhere
    assert d(pr("BLOCKED", checks=(dict(ok, status="IN_PROGRESS"),))) == "wait"
    assert d(pr("UNSTABLE", checks=(ok, dict(red, name="sonar")))) == "hold"
    assert d(pr("UNKNOWN")) == "wait"
    assert d(pr("CLEAN", opened_by="octocat")) == "hold"
    assert d(pr("CLEAN", commit_count=14)) == "hold"
    assert (
        d(pr("BEHIND"), [asked("rebase", f"2026-10-0{i}T00:00:00Z") for i in (6, 7, 8)]) == "rebase"
    )  # last month's nudges expired

    node = {
        "number": 7, "title": t, "body": "", "state": "OPEN", "isDraft": False, "mergeStateStatus": "CLEAN", "headRefOid": "abc", "headRefName": "dependabot/x",
        "baseRefName": "main", "url": "u", "repository": {"nameWithOwner": "o/r"}, "author": {"login": "dependabot"},
        "commits": {"totalCount": 1, "nodes": [{"commit": {"committedDate": "2026-11-09T09:00:00Z", "authors": {"nodes": [
            {"name": "dependabot[bot]", "email": "49699333+dependabot[bot]@users.noreply.github.com", "user": None}]}}}]},
        "comments": {"nodes": [{"body": "@dependabot rebase", "createdAt": "2026-11-11T11:50:00Z"}, {"body": "nice", "createdAt": "2026-11-11T11:51:00Z"}]},
        "tip": {"nodes": [{"commit": {"statusCheckRollup": {"contexts": {"nodes": [
            {"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS", "startedAt": "2026-11-09T10:00:00Z",
             "detailsUrl": "https://github.com/o/r/actions/runs/42/job/1", "checkSuite": {"workflowRun": {"workflow": {"name": "CI"}}}}]}}}}]},
    }  # fmt: skip
    flat = normalise(node)
    assert (
        flat["repo"],
        flat["opened_by"],
        flat["commit_count"],
        flat["statusCheckRollup"][0]["workflowName"],
    ) == ("o/r", "dependabot", 1, "CI")
    assert flat["commands"] == [{"verb": "rebase", "created_at": "2026-11-11T11:50:00Z"}]
    assert decide(flat, flat["commands"], False, now)[0] == "merge"
    human = json.loads(json.dumps(node))
    human["commits"]["nodes"][0]["commit"]["authors"]["nodes"].append(
        {"name": "Mona", "email": "m@x", "user": {"login": "octocat"}}
    )
    assert decide(normalise(human), [], False, now) == (
        "hold",
        "foreign commits by octocat",
    )
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        held = [{"repo": "o/r", "pr": 7, "verb": "hold", "reason": "major: x 1 → 2"}]
        assert notify_if_changed(held, "false", Path(tmp)) is False and not (Path(tmp) / "notified.sha256").exists()
        assert notify_if_changed(held, "true", Path(tmp)) is True and (Path(tmp) / "notified.sha256").exists()
        assert (
            notify_if_changed(held, "false", Path(tmp)) is True
        )  # same list, already delivered: the command is not run
    print("deps-train self-test: ok")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument(
        "--org",
        default=os.environ.get("DEPS_TRAIN_ORG", ""),
        help="the organisation (or user) to read; or set DEPS_TRAIN_ORG",
    )
    ap.add_argument(
        "--repo",
        action="append",
        default=[],
        help="only this repo (repeatable); default: every repo with an open Dependabot PR",
    )
    ap.add_argument(
        "--exclude-repo",
        action="append",
        default=[],
        help="skip this repo (repeatable), e.g. a mirror that is delivered elsewhere",
    )
    ap.add_argument(
        "--exclude-pr",
        action="append",
        default=[],
        help="skip this PR, as repo#number (repeatable)",
    )
    ap.add_argument(
        "--allow-major",
        action="store_true",
        help="merge majors too (after someone has read the release notes)",
    )
    ap.add_argument("--dry-run", action="store_true", help="decide and print; change nothing")
    ap.add_argument(
        "--loop-minutes",
        type=float,
        default=0,
        help="repeat passes until nothing is in flight or this long has passed",
    )
    ap.add_argument(
        "--interval",
        type=float,
        default=120,
        help="seconds between passes with --loop-minutes",
    )
    ap.add_argument(
        "--notify-cmd",
        default=os.environ.get("DEPS_TRAIN_NOTIFY_CMD", ""),
        help="command that receives one line when the hold list changes",
    )
    ap.add_argument(
        "--state-dir",
        default=os.path.join(
            os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"),
            "deps-train",
        ),
    )
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()

    if not args.org:
        ap.error("--org is required (or set DEPS_TRAIN_ORG)")
    if not shutil.which("gh"):
        ap.error("the GitHub CLI (gh) is not on PATH; install it from https://cli.github.com/")
    ensure_token()
    state_dir = Path(args.state_dir)
    deadline = time.monotonic() + args.loop_minutes * 60
    merged: list[dict] = []
    rows: list[dict] = []
    while True:
        stamp = dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
        print(f"── deps-train {stamp}{' (dry run)' if args.dry_run else ''}", flush=True)
        try:
            rows, budget = run_pass(args)
        except (RuntimeError, subprocess.TimeoutExpired, KeyError, ValueError) as e:
            limited = "rate limit" in str(e).lower()
            print(
                f"{'skipped' if limited else 'error'}  could not read the open PRs: {e}",
                flush=True,
            )
            return 0 if limited else 1  # an empty budget refills by itself; anything else should page
        merged += [r for r in rows if r["verb"] == "merged"]
        if not args.dry_run:
            record(rows, state_dir)
        print(
            f"{summary(rows)} · GraphQL cost {budget['cost']}, {budget['remaining']} left",
            flush=True,
        )
        moving = any(r["verb"] in ("merged", "wait", "queue", "rebase", "recreate", "rerun") for r in rows)
        if budget["remaining"] < LOW_BUDGET:
            print(
                f"stopping: the shared GraphQL budget is low (resets {budget['resetAt']})",
                flush=True,
            )
            break
        if args.dry_run or not moving or time.monotonic() + args.interval > deadline:
            break
        time.sleep(args.interval)

    if not args.dry_run:
        state_dir.mkdir(parents=True, exist_ok=True)
        report = {
            "finished": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "merged": merged,
            "rows": rows,
        }
        (state_dir / "last.json").write_text(json.dumps(report, indent=1, ensure_ascii=False) + "\n")
        if args.notify_cmd and not notify_if_changed(rows, args.notify_cmd, state_dir):
            print(
                "error    the hold notice was not delivered; the next pass retries it",
                flush=True,
            )
            return 1  # the merges are done, but a train nobody hears from must show up as a failed unit
    return 0


if __name__ == "__main__":
    sys.exit(main())
