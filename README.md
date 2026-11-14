# deps-train

One pass over every open Dependabot pull request in a GitHub organisation. It merges the ones that are safe, nudges
the ones that are only stale, and holds the rest with a reason you can read. Run it on a timer and the weekly batch
clears itself.

It is one Python file with no dependencies besides the `gh` CLI.

```console
$ deps-train --org acme --dry-run
── deps-train 2026-01-02 10:15:22 (dry run)
merge    api#7                            patch: requests 2.32.3 → 2.32.4
hold     api#8                            major: django 4.2.2 → 5.0.1
rebase   web#3                            behind its base (strict ruleset)
hold     web#4                            foreign commits by octocat
total: hold 2, merge 1, rebase 1 · GraphQL cost 4, 4996 left
```

## What it decides

| Verb | When |
| --- | --- |
| `merge` | Authored by Dependabot from the first commit to the last, a minor or patch bump, and GitHub reports the PR as clean |
| `rebase` | Behind its base, or red while behind its base. It asks Dependabot to rebase, at most 3 times per PR per week |
| `recreate` | Conflicts with its base, or Dependabot ignored a rebase request for 45 minutes |
| `rerun` | A check was cancelled and nothing is red. At most 3 attempts per run |
| `wait` | CI or Dependabot is still working on it |
| `hold` | A major bump, a bump it cannot parse, a Docker image minor, red on a current base, commits by anyone else, a draft, or a PR that stopped moving |

A hold is the tool saying that a person should look. It never merges one. `--allow-major` exists for the day someone
has read the release notes.

Three rules keep it from making things worse:

- **The merge names the commit that was judged.** It sends `sha=<head>` with the merge, so a head that moved between
  the read and the merge is refused by GitHub instead of merged unseen.
- **The branch goes last.** It deletes the branch only after GitHub confirms `merged: true`. A refused merge keeps
  its head.
- **One nudge per repository per pass.** Every nudge starts a full CI run, and with a strict ruleset each merge puts
  the other PRs behind anyway. A repository with a PR in flight gets no nudge at all.

## Every decision is written down

A real pass appends one JSON line per PR to `decisions.jsonl` in the state directory
(`~/.local/state/deps-train` by default): the time, the verb, the reason and the head commit the decision was made
on. The file is append-only. When someone asks why a bump went in on a Tuesday night, the answer is a `grep`.

```json
{"at": "2026-01-02T13:15:22+00:00", "repo": "acme/api", "pr": 7, "verb": "merged", "reason": "ffffffffff · patch: requests 2.32.3 → 2.32.4", "title": "chore(deps): bump requests from 2.32.3 to 2.32.4", "url": "https://github.com/acme/api/pull/7", "head": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}
```

`last.json` in the same directory holds the latest pass in full.

## What it costs

The GraphQL API gives a token 5000 points an hour, and every other tool on that token draws from the same pool.
`gh pr list --json statusCheckRollup,commits` costs about 31 points per repository. The first version of this tool
called it once per repository, and six passes in ten minutes emptied the pool for everything else on the account.

So the whole organisation is now read with one search query: about 4 points per 25 open PRs. Every change (merge,
comment, re-run, branch delete) goes over REST, which has its own budget. Each pass prints what it spent and what is
left. Below 500 points a looping run stops, and a pass that finds the pool empty skips instead of failing.

## Install

You need Python 3.10 or newer and the [GitHub CLI](https://cli.github.com/).

```bash
pipx install git+https://github.com/yolo-labz/deps-train
```

Or run it without installing:

```bash
uvx --from git+https://github.com/yolo-labz/deps-train deps-train --org <your-org> --dry-run
```

Or take the single file:

```bash
curl -fsSLO https://raw.githubusercontent.com/yolo-labz/deps-train/main/deps_train.py
python3 deps_train.py --org <your-org> --dry-run
```

The token comes from `GH_TOKEN`, `GITHUB_TOKEN`, or the `github.com` line of `~/.git-credentials`. It needs the
`repo` scope and nothing else. A head authored only by Dependabot merges without the `workflow` scope, even when it
touches a workflow file. That is one reason commits by anyone else are a hold, and why the tool never updates a
branch itself.

## Use

Start with a dry run. It reads, decides, prints and changes nothing:

```bash
deps-train --org <your-org> --dry-run
```

Then a real pass:

```bash
deps-train --org <your-org>
```

Useful flags:

| Flag | Effect |
| --- | --- |
| `--repo NAME` | Only this repository. Repeatable |
| `--exclude-repo NAME` | Skip this repository, for example a mirror that is delivered elsewhere. Repeatable |
| `--exclude-pr repo#N` | Skip one PR. Repeatable |
| `--loop-minutes N` | Repeat passes until nothing is in flight or N minutes have passed |
| `--notify-cmd CMD` | Run `CMD "<one line>"` when the list of held PRs changes. A hold that was already reported stays quiet, and a notice that failed to deliver is retried on the next pass |
| `--state-dir DIR` | Where `decisions.jsonl` and `last.json` go |

`--org` can also come from `DEPS_TRAIN_ORG`.

### On a timer

Each pass is stateless and idempotent, so a timer is all the scheduling it needs. `examples/` has a systemd user
service and a 30-minute timer:

```bash
mkdir -p ~/.config/systemd/user ~/.config/deps-train
cp examples/deps-train.service examples/deps-train.timer ~/.config/systemd/user/
printf 'DEPS_TRAIN_ORG=<your-org>\nGH_TOKEN=<token>\n' > ~/.config/deps-train/env
chmod 600 ~/.config/deps-train/env
systemctl --user enable --now deps-train.timer
```

If the hold notice cannot be delivered, the pass exits 1 after finishing its merges, so a train nobody hears from
shows up as a failed unit.

## What a merge here does not prove

A green pull request says the PR checks passed on that head. It says nothing about release, deploy or scheduled
workflows, which a PR does not run. That is why majors and Docker image minors are holds: `python:3.12-slim` to
`3.15-slim` is a semver minor and a new interpreter.

Grouped Dependabot PRs are judged by their worst member. If the PR body is truncated and the tool cannot read every
version, it holds.

## Tests

```bash
python3 deps_train.py --self-test     # the decision table, no network
pip install pytest && pytest          # the same, plus full passes against a fake gh
```

The suite puts a fake `gh` first on `PATH`, runs real passes against it, and checks the calls that went out: one
merge with the judged `sha`, the branch delete after it, one nudge, and the lines in `decisions.jsonl`.

## License

MIT. See [LICENSE](LICENSE).
