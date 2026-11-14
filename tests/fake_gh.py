#!/usr/bin/env python3
"""A stand-in for `gh` that answers from fixtures and records every call. No network.

FAKE_GH_LOG: file that receives one JSON line per call (the argv).
FAKE_GH_STATE: file holding the set of merged PRs, so a read after a merge sees it.
"""

import json
import os
import re
import sys
from pathlib import Path

BOT = {"name": "dependabot[bot]", "email": "49699333+dependabot[bot]@users.noreply.github.com", "user": None}
GREEN = {
    "__typename": "CheckRun",
    "name": "ci",
    "status": "COMPLETED",
    "conclusion": "SUCCESS",
    "startedAt": "2026-01-02T10:00:00Z",
    "detailsUrl": "https://github.com/acme/api/actions/runs/42/job/1",
    "checkSuite": {"workflowRun": {"workflow": {"name": "CI"}}},
}


def node(repo: str, number: int, title: str, state: str, sha: str, authors=(BOT,)) -> dict:
    return {
        "number": number,
        "title": title,
        "body": "",
        "state": "OPEN",
        "isDraft": False,
        "mergeStateStatus": state,
        "headRefOid": sha,
        "headRefName": f"dependabot/pip/pkg-{number}",
        "baseRefName": "main",
        "url": f"https://github.com/{repo}/pull/{number}",
        "repository": {"nameWithOwner": repo},
        "author": {"login": "dependabot"},
        "commits": {
            "totalCount": 1,
            "nodes": [{"commit": {"committedDate": "2026-01-02T09:00:00Z", "authors": {"nodes": list(authors)}}}],
        },
        "comments": {"nodes": []},
        "tip": {"nodes": [{"commit": {"statusCheckRollup": {"contexts": {"nodes": [GREEN]}}}}]},
    }


NODES = [
    node("acme/api", 7, "chore(deps): bump requests from 2.32.3 to 2.32.4", "CLEAN", "a" * 40),
    node("acme/api", 8, "chore(deps): bump django from 4.2.2 to 5.0.1", "CLEAN", "b" * 40),
    node("acme/web", 3, "chore(deps): bump vite from 6.1.0 to 6.2.0", "BEHIND", "c" * 40),
    node(
        "acme/web",
        4,
        "chore(deps): bump zod from 3.23.8 to 3.23.9",
        "CLEAN",
        "d" * 40,
        authors=(BOT, {"name": "Mona", "email": "m@x", "user": {"login": "octocat"}}),
    ),
]


def main() -> int:
    argv = sys.argv[1:]
    log = os.environ.get("FAKE_GH_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps(argv) + "\n")
    state = Path(os.environ.get("FAKE_GH_STATE", os.devnull))
    merged = set(state.read_text().split()) if state.is_file() else set()
    joined = " ".join(argv)

    if argv[:2] == ["api", "graphql"]:
        print(
            json.dumps(
                {
                    "data": {
                        "rateLimit": {"cost": 4, "remaining": 4996, "resetAt": "2026-01-02T11:00:00Z"},
                        "search": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": NODES},
                    }
                }
            )
        )
        return 0
    m = re.search(r"repos/(\S+)/pulls/(\d+)/merge", joined)
    if m and "PUT" in argv:
        if os.environ.get("FAKE_GH_REFUSE_MERGE"):
            print("Base branch was modified. Review and try the merge again.", file=sys.stderr)
            return 1
        if state.name != "null":
            state.write_text(" ".join(sorted(merged | {f"{m.group(1)}#{m.group(2)}"})))
        print(json.dumps({"merged": True}))
        return 0
    m = re.search(r"repos/(\S+)/pulls/(\d+)$", " ".join(a for a in argv if not a.startswith("{")).split(" --jq")[0])
    if m:
        done = f"{m.group(1)}#{m.group(2)}" in merged
        print(json.dumps({"merged": done, "merge_commit_sha": "f" * 40 if done else None}))
        return 0
    if "/compare/" in joined:
        print("2")
        return 0
    if "DELETE" in argv or "/comments" in joined:
        return 0
    print(f"fake gh: unexpected call {argv}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
