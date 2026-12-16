# Dash Roadmap Manager

The CLI plans GitHub Projects setup, syncs roadmap metrics from GitHub and PR
Hygiene, and renders digests from a local snapshot. Platform is configured in
`teams/platform/`. See [the data contract](docs/SPEC.md) for the schemas.

## Setup

Install [uv](https://docs.astral.sh/uv/) and the [GitHub CLI](https://cli.github.com/).
Use a GitHub account with read access to the project and repositories.

```sh
uv sync --dev
git config core.hooksPath .githooks
gh auth status
```

Use the GitHub CLI scope `read:project` for read-only Project queries, including
`bootstrap` dry runs and `sync`. Project writes with `--apply` require the
`project` scope. [GitHub Projects API authentication](https://docs.github.com/en/issues/planning-and-tracking-with-projects/automating-your-project/using-the-api-to-manage-projects#authentication)

The hooks scan staged blobs and outgoing commit trees. CI also scans all
tracked Git index blobs and runs lint and tests.

## Read-only GitHub workflow

```sh
uv run dash-roadmap bootstrap --team platform --state-dir /tmp/dash-roadmap-dryrun
uv run dash-roadmap sync --team platform --state-dir /tmp/dash-roadmap-dryrun
uv run dash-roadmap digest --team platform --state-dir /tmp/dash-roadmap-dryrun --format slack
```

`bootstrap` reports the candidate drafts, field and milestone changes, and
epics to create or attach. `sync` writes a local snapshot and reports any
incomplete GitHub reads, missing PRs, or stale PR Hygiene feeds. `digest`
renders Slack text, Markdown, or a Slack-ready JSON payload (`--format json`)
from the saved snapshot.

## Developer roadmap and tracking

```sh
uv run dash-roadmap show --team platform --refresh
uv run dash-roadmap show --team platform --release 5.2 --mine --format json
uv run dash-roadmap show --team platform --epic 5.2/pq-identity-keys
uv run dash-roadmap link-pr --team platform --pr 123 --epic 5.2/pq-identity-keys --priority high --assign @me
uv run dash-roadmap move --team platform --epic 5.2/pq-identity-keys --status 'In Progress' --health 'On Track'
uv run dash-roadmap move --team platform --issue 123 --repo dashpay/grovedb --status 'In Progress'
```

From another checkout, run `uv run --project "$DASH_ROADMAP_HOME" dash-roadmap`
with the same arguments and point `DASH_ROADMAP_HOME` at a `dashpay/roadmap`
checkout. `show` reads the local snapshot and prints plain text by default.
`--refresh` runs a read-only GitHub sync and writes a new local snapshot.
`show` warns when the snapshot exceeds the team's configured freshness limit
and sets `stale` in JSON. It exits `3` if a refresh produces a partial snapshot
and still displays the available data. `--owner LOGIN` and `--mine` select owned
epics and linked PRs by author or recorded review participation. Owner queues
and slot counts come from PR Hygiene. Unmapped PRs are listed at team scope and
can be filtered by author.

`link-pr` and `move` print JSON plans by default. After reviewing the plan,
repeat the command with `--apply` to write the changes. Write access to the
target repositories is required, and Project field updates also require the
GitHub `project` scope. Both commands accept `--assign LOGIN` or `--assign @me`
to add an assignee and check eligibility against the target repository in the
preview. `link-pr` accepts `--repo OWNER/REPO` for a tracked sibling
repository. It sets release milestones on PRs in the team's primary repository
and uses a qualified epic issue reference for sibling PRs when the issue is
known. The plan shows existing Roadmap trailers and the previous milestone
when a change is planned. `move --issue NUMBER` targets an issue already on
the configured Project, using the primary repository by default or a tracked
sibling with `--repo OWNER/REPO`. `move --epic KEY` uses the primary repository.
Status and Health option names are case-insensitive. `--bot-safe` refuses all
three developer commands with exit `2` and the `bot_safe_command_refused` code
on stdout.

## Applying reviewed changes

With appropriate GitHub permissions, `bootstrap --apply` applies field,
milestone, and epic changes. Use `--write-archive-plan review.json` during a dry
run to write the draft candidates under the team's `backups/` directory. After
reviewing and removing entries you want to keep, pass
`--apply --archive-plan backups/review.json` to archive the remaining
eligible drafts. Bootstrap fills missing due dates on open milestones and
requires `--update-due-dates` to replace existing due dates.

`sync --sync-project` previews changes to the bot-owned PR Hygiene Summary
field. Add `--apply` to write changed summaries for epics with complete data.

## Transcripts, drift, and DashPM

Layer B adds meeting transcripts and evidence-grounded drift findings. Private
bindings (Slack channel, Drive folder, Calendar filters, Drive search) live in
`$DASH_ROADMAP_STATE_DIR/teams/<team>/local.yml` or the
`DASH_ROADMAP_DRIVE_FOLDER_ID`, `DASH_ROADMAP_SLACK_CHANNEL_ID`,
`DASH_ROADMAP_CALENDAR_ID`, and `DASH_ROADMAP_CALENDAR_TITLES` environment
variables. See [the DashPM setup guide](docs/DASHPM_SETUP.md) for the template,
credentials, and the staged Slack rollout.

```sh
uv run dash-roadmap fetch-transcripts --team platform --dry-run
uv run dash-roadmap fetch-transcripts --team platform
uv run dash-roadmap drift --team platform
uv run dash-roadmap drift --team platform --input-report candidate.json --dry-run
uv run dash-roadmap digest --team platform --include-drift
uv run dash-roadmap digest --team platform --include-drift --summary-only
uv run dash-roadmap digest --team platform --include-drift --post-slack
uv run dash-roadmap digest --team platform --include-drift --out-file latest-digest.md
```

`fetch-transcripts` reads Google Docs and text or subtitle files (`.txt`,
`.md`, `.vtt`, `.srt`, up to 10 MiB each) from the Drive folder, Google Docs
attached to matching Google Calendar events (Google Meet with Gemini notes), or
both, using `DASH_ROADMAP_GOOGLE_ACCESS_TOKEN`, and tracks progress in
`drive-cursor.json`. A `drive_search` source with `provider: orca` finds
transcripts through the local `orca drive search` and `orca drive read` CLI
instead, which manages the Google sign-in itself, so no access token is needed.
`drift` sends the snapshot and transcripts to a tool-less LLM API
(`DASH_ROADMAP_LLM_URL`, `DASH_ROADMAP_LLM_API_KEY`, `DASH_ROADMAP_LLM_MODEL`;
HTTPS, or plain HTTP only on a loopback host such as a local proxy),
or verifies a candidate report with `--input-report`, and keeps only findings
whose citations match the snapshot or a hashed transcript exactly. `digest
--include-drift` re-verifies stored findings and warns when the report is
stale or had rejected findings. `--summary-only` prints only a status code and
integer counts, and `--post-slack` posts the Slack digest to
`slack.channel_id` with `DASH_ROADMAP_SLACK_BOT_TOKEN` and prints only the
delivery status, so an agent never reads untrusted text. `--out-file
<name>.md` writes the rendered digest (Markdown by default) into the team state
directory and prints only its size, so another tool can post the file.
`fetch-transcripts`
and `drift` print counts only; `fetch-transcripts --reset-cursor` starts over
after the transcript source (Drive folder, calendar filters, or Drive search) changes. Agents pass `--bot-safe` so stdout holds
only fixed codes and integer counts and failures print
`{"ok": false, "error_code": ...}` with empty stderr. `sync` exits `0` when
complete, `3` when it wrote a snapshot with incomplete GitHub or PR Hygiene
data, `1` when it failed without writing one, and `2` on unsafe state paths
or invalid configuration.

## Runtime data

The CLI stores runtime files under `$DASH_ROADMAP_STATE_DIR/teams/<team>/`.
The default root is `~/.dash-roadmap`. Use the same state root for all
bootstrap processes managing a team so they share its lock. Every state
directory must be outside Git worktrees and repositories. Keep snapshots,
archive plans, transcripts, private channel, folder, and calendar IDs, and credentials
out of Git, including `local.yml`, `drive-cursor.json`, `transcripts/`, and
`drift-report.json`. The state guard refuses symlinked files and directories. On
macOS it recognizes the system-owned `/tmp` alias for `/private/tmp`.
