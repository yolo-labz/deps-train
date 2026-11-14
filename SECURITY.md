# Security Policy

`deps-train` merges pull requests with your token. A way to make it merge something its policy says it should hold
is a vulnerability, and so is a way to make it leak the token.

## Reporting a vulnerability

Do not open a public issue. Use GitHub's private vulnerability reporting:

<https://github.com/yolo-labz/deps-train/security/advisories/new>

Please include the commit you were running, a reproducer, and the impact you believe it has.

## What to expect

| Phase | Target |
| --- | --- |
| Acknowledgement | within 72 hours |
| Triage and severity | within 7 days |
| Fix released | within 30 days (high or critical), 90 days (medium or low) |

## Scope notes

- The token is read from the environment or `~/.git-credentials` and passed to `gh` through the environment. It is
  never written to the state directory or printed.
- The tool trusts GitHub's answer about who authored each commit of a head. A PR with a commit by anyone other than
  Dependabot is held.
- `--notify-cmd` runs a command you configured, with one line of text as its last argument. PR titles from
  Dependabot can appear in that text, so treat the argument as data, not as a shell string.
