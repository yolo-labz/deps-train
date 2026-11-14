"""End-to-end passes against a fake `gh`, plus the built-in policy self-test. No network."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import deps_train

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def train(tmp_path):
    """Run deps-train with a fake `gh` first on PATH; returns (run, calls, state_dir)."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    gh = bindir / "gh"
    shutil.copy(ROOT / "tests" / "fake_gh.py", gh)
    gh.write_text(f"#!{sys.executable}\n" + gh.read_text())
    gh.chmod(0o755)
    log, state_dir = tmp_path / "calls.jsonl", tmp_path / "state"
    env = {
        **os.environ,
        "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
        "GH_TOKEN": "not-a-real-token",
        "FAKE_GH_LOG": str(log),
        "FAKE_GH_STATE": str(tmp_path / "merged"),
    }

    def run(*args, **extra_env):
        return subprocess.run(
            [sys.executable, str(ROOT / "deps_train.py"), "--org", "acme", "--state-dir", str(state_dir), *args],
            capture_output=True,
            text=True,
            env={**env, **extra_env},
            timeout=60,
            check=False,
        )

    def calls():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.is_file() else []

    return run, calls, state_dir


def rows(stdout: str) -> dict[str, str]:
    """{'api#7': 'merge', ...} from the printed table."""
    out = {}
    for line in stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and "#" in parts[1]:
            out[parts[1]] = parts[0]
    return out


def test_policy_self_test():
    assert deps_train.self_test() == 0


def test_dry_run_decides_and_changes_nothing(train):
    run, calls, state_dir = train
    p = run("--dry-run")
    assert p.returncode == 0, p.stderr
    assert rows(p.stdout) == {"api#7": "merge", "api#8": "hold", "web#3": "rebase", "web#4": "hold"}
    assert "major: django 4.2.2 → 5.0.1" in p.stdout
    assert "foreign commits by octocat" in p.stdout
    assert "GraphQL cost 4, 4996 left" in p.stdout
    # one read, nothing written: not to GitHub, not to disk
    assert [c[:2] for c in calls()] == [["api", "graphql"]]
    assert not state_dir.exists()


def test_real_pass_merges_on_the_pinned_head_and_logs_every_decision(train):
    run, calls, state_dir = train
    p = run()
    assert p.returncode == 0, p.stderr
    assert rows(p.stdout) == {"api#7": "merged", "api#8": "hold", "web#3": "rebase", "web#4": "hold"}

    puts = [c for c in calls() if "PUT" in c]
    assert len(puts) == 1, "exactly one merge: the patch bump"
    assert "repos/acme/api/pulls/7/merge" in puts[0]
    assert f"sha={'a' * 40}" in puts[0], "the merge names the commit that was judged"
    assert "merge_method=squash" in puts[0]
    # the branch goes only after the merge is confirmed
    order = [" ".join(c) for c in calls()]
    put = next(i for i, c in enumerate(order) if "PUT" in c)
    delete = next(i for i, c in enumerate(order) if "DELETE" in c)
    assert put < delete
    # one nudge for the stale PR, none for the held ones
    comments = [c for c in calls() if any("/comments" in a for a in c)]
    assert len(comments) == 1 and "body=@dependabot rebase" in comments[0]

    log = [json.loads(line) for line in (state_dir / "decisions.jsonl").read_text().splitlines()]
    assert {(r["repo"], r["pr"], r["verb"]) for r in log} == {
        ("acme/api", 7, "merged"),
        ("acme/api", 8, "hold"),
        ("acme/web", 3, "rebase"),
        ("acme/web", 4, "hold"),
    }
    assert all(r["at"] and r["reason"] and len(r["head"]) == 40 for r in log)

    # a second pass appends; it never rewrites what was decided before
    run()
    assert len((state_dir / "decisions.jsonl").read_text().splitlines()) == 8


def test_a_refused_merge_keeps_the_branch(train):
    run, calls, _ = train
    p = run(FAKE_GH_REFUSE_MERGE="1")
    assert p.returncode == 0, p.stderr
    assert rows(p.stdout)["api#7"] == "queue"
    assert "merge refused: Base branch was modified" in p.stdout
    assert not [c for c in calls() if "DELETE" in c]


def test_org_is_required(train):
    p = subprocess.run(
        [sys.executable, str(ROOT / "deps_train.py"), "--dry-run"],
        capture_output=True,
        text=True,
        env={k: v for k, v in os.environ.items() if k != "DEPS_TRAIN_ORG"},
        check=False,
    )
    assert p.returncode == 2 and "--org is required" in p.stderr


def test_a_missing_gh_is_one_line_not_a_traceback(tmp_path):
    p = subprocess.run(
        [sys.executable, str(ROOT / "deps_train.py"), "--org", "acme", "--dry-run"],
        capture_output=True,
        text=True,
        env={"PATH": str(tmp_path)},
        check=False,
    )
    assert p.returncode == 2 and "gh) is not on PATH" in p.stderr and "Traceback" not in p.stderr
