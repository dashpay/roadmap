# Dash Roadmap Manager

Dash Roadmap Manager builds a release graph from the Decisions Register, GitHub,
and PR Hygiene. It ranks actions, verifies meeting evidence, and renders a
native Slack card. It also shows QA result counts for a release that configures
them. Platform configuration lives in `teams/platform/`.
[Architecture and data contracts](docs/SPEC.md)

## Setup

Install uv and the GitHub CLI. Authenticate a GitHub account with read access to
the configured repositories and export your personal PR Status token as
`DASH_ROADMAP_DECISIONS_TOKEN`. The CLI uses the token for read-only register
requests. [uv](https://docs.astral.sh/uv/) · [GitHub CLI](https://cli.github.com/)

```sh
uv sync --dev
git config core.hooksPath .githooks
gh auth status
```

The hooks scan staged blobs and outgoing commit trees. CI also scans tracked
Git index blobs and runs lint and tests.

## Read-only developer view

```sh
uv run dash-roadmap show --team platform --refresh
uv run dash-roadmap show --team platform --release 5.2 --mine --format json
uv run dash-roadmap show --team platform --owner LOGIN
uv run dash-roadmap show --team platform --epic R-13
```

`show` lists gates and their states, epics and open work, ranked actions, and
untracked PRs. Use the `R-n` ID shown in the register roadmap. A PR joins an epic
when someone adds it in PR Status or when it closes an issue listed in that epic.
`--mine` looks up your authenticated GitHub login. Both login filters select
actions assigned to that login and PRs where the login is the author, a requested
approver, or an objector. They also select the associated epics.

`show` uses `~/.dash-roadmap-dev`, overridable with
`DASH_ROADMAP_DEV_STATE_DIR` or `--state-dir`. It ignores
`DASH_ROADMAP_STATE_DIR` and refuses the default bot root. Use
`uv run --project "$DASH_ROADMAP_HOME" dash-roadmap` from another checkout,
with `DASH_ROADMAP_HOME` pointing at the roadmap checkout.

A cached view exits `0` and includes coverage and a warning in text and JSON.
If there is no cached snapshot, it exits `1` with a `--refresh` hint.
A refresh exits `0` for a complete snapshot and `3` for a partial one.
Without a personal token, a refresh still lists open release PRs and exits
`3`. `show` is a human-facing command and refuses `--bot-safe`.

## Sync, transcripts, and digest

```sh
uv run dash-roadmap sync --team platform
uv run dash-roadmap fetch-transcripts --team platform --dry-run
uv run dash-roadmap fetch-transcripts --team platform
uv run dash-roadmap drift --team platform
uv run dash-roadmap drift --team platform --input-report candidate.json --dry-run
uv run dash-roadmap digest --team platform --include-drift
uv run dash-roadmap digest --team platform --include-drift --summary-only
uv run dash-roadmap digest --team platform --include-drift --post-slack
```

`sync` exits `0` when complete, `3` after writing a partial snapshot, `1` when
the sync fails, and `2` for an unsafe path or invalid configuration. An unread
register or failed graph makes the snapshot partial.

`fetch-transcripts` mirrors new Google Docs and text or subtitle files up to
10 MiB per file. It supports a Drive folder, Google Docs attached to matching
Calendar events, and Drive search through Orca. It saves progress in
`drive-cursor.json`. After changing sources, use `--reset-cursor`.
`drift` verifies citations against the snapshot and the hashed transcripts.
It accepts a candidate report or calls a tool-less LLM endpoint.

`digest --include-drift` re-verifies saved findings. `--post-slack` validates
every message and records one attempt per team per UTC date before sending the
first message. A second attempt reports `delivery_already_attempted` and exits
`1`. `--summary-only` reports codes and counts. Operators can use
`--slack-blocks-file` and `--preview-html` with an explicit isolated state
root. [DashPM setup and delivery policy](docs/DASHPM_SETUP.md)

## Runtime data

The default runtime root for scheduled commands is `~/.dash-roadmap`.
Set `DASH_ROADMAP_STATE_DIR` or pass `--state-dir` to use another root.
Keep everything under `teams/<team>/` in that root outside Git, including
`local.yml`, transcripts, snapshots, `graph-history/`, and `delivery/`.
Use a shared root for scheduled and manual delivery attempts so they share
the daily claim. The state guard refuses symlinks and recognizes the macOS
system alias from `/tmp` to `/private/tmp`.
