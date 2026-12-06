# Working in this repository

Guidance for AI agents opening a branch or a pull request here. The same rules
apply to human contributors; the [Contribution Guide](docusaurus/docs/developers/contributing.md)
carries the full workflow, the test commands and the review checklist.

## Branch names start with `preview/`

`master` is the only branch without the prefix. Everything else starts with it:

```bash
git switch master
git pull upstream master
git switch -c preview/<short-topic>
```

`preview/` marks a branch as a candidate: it exists to be reviewed, built and
deployed as a preview, never to be released as-is. `master` carries releases.
Name the topic after the change rather than the tool that made it --
`preview/proxy-egress-report`, `preview/sftp-session-cap`.

The `Branch names` workflow checks this on every push and every pull request and
fails the run with the expected prefix in the message. Push the branch once it
is created, so a wrong name surfaces in seconds instead of at review time.

## A pull request is ready when

- `preview/` branch pushed, pull request targeting `master` from the fork.
- `pytest`, `mypy . --follow-untyped-imports --check-untyped-defs` and
  `ruff check .` pass locally, with `black` clean on the files the branch
  touches.
- `CHANGELOG.md` has an `[Unreleased]` entry for every user-visible change, and
  the affected pages under `docusaurus/docs/` are updated in the same branch.
- New behaviour has tests that fail without the change.
