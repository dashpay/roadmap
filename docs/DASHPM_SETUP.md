# DashPM setup guide

`DashPM` is the dedicated Orca bot that runs the `dash-roadmap` CLI for a team and
reports roadmap status, meeting drift, and digests to team leads. This guide covers
the Platform rollout. The bot's rules live in [`skills/dashpm/SOUL.md`](../skills/dashpm/SOUL.md)
and its playbook in [`skills/dashpm/roadmap-ops/SKILL.md`](../skills/dashpm/roadmap-ops/SKILL.md).

Everything in this repository is public. Real Slack channel IDs, Slack user IDs, Google
Drive folder IDs, Google Calendar IDs, meeting document links, tokens, and API keys go
only into the private state directory or the bot's environment, never into Git.

## 1. Create the bot

1. In Orca, create a dedicated bot named `DashPM` with its own folder workspace.
   Attach no other repositories or folders.
2. Set `hostMcpServers: false` so the bot inherits no MCP tools.
3. Copy `skills/dashpm/SOUL.md` into the bot's `SOUL.md` and install
   `skills/dashpm/roadmap-ops/` as a bot skill. Keep the bot's `MEMORY.md` separate from
   every other bot.
4. Clone `dashpay/roadmap` into the bot folder and run `uv sync`.
5. Point `DASH_ROADMAP_STATE_DIR` at a directory inside the bot folder that is **not** in
   a Git checkout, for example `<bot folder>/state`. The state guard refuses to write
   inside any Git repository.

## 2. Private bindings (`local.yml`)

Create `$DASH_ROADMAP_STATE_DIR/teams/platform/local.yml` with mode `0600`. Start from this
template and replace every `REPLACE_WITH_...` value; the CLI rejects placeholders at
runtime with an error that names the field to fix.

```yaml
schema_version: 1
team: platform
slack:
  stage: 1                                 # 1, 2, or 3 (see rollout below)
  channel_id: "REPLACE_WITH_SLACK_CHANNEL_ID"
  mention_leads: ["REPLACE_WITH_SLACK_USER_ID"]
drive:                                     # optional when calendar or drive_search is set
  folder_id: "REPLACE_WITH_DRIVE_FOLDER_ID"
  account_hint: "REPLACE_WITH_WORKSPACE_EMAIL"
calendar:                                  # optional when drive.folder_id or drive_search is set
  calendar_id: "primary"                   # or "REPLACE_WITH_CALENDAR_ID" for a group calendar
  title_patterns: ["REPLACE_WITH_MEETING_TITLE"]
  recurring_event_ids: []                  # optional exact recurringEventId allowlist
  lookback_days: 30                        # 1 to 365
  docs_api: false                          # true: read every Google Docs tab through the Docs API
drive_search:                              # optional: Drive search through the local Orca CLI
  provider: "orca"                         # currently only "orca"
  query: "Platform standup"                # search words passed to `orca drive search`
  name_prefix: "Platform standup -"        # optional case-insensitive file name prefix
  mime_types: ["application/vnd.google-apps.document"]  # default: Google Docs only
  account: "REPLACE_WITH_WORKSPACE_EMAIL"  # optional; passed as --account when several are connected
  lookback_days: 30                        # 1 to 365
```

`fetch-transcripts` needs at least one source: `drive.folder_id`, a `calendar` block, a
`drive_search` block, or any combination. `DASH_ROADMAP_DRIVE_FOLDER_ID`, `DASH_ROADMAP_SLACK_CHANNEL_ID`,
`DASH_ROADMAP_CALENDAR_ID`, and `DASH_ROADMAP_CALENDAR_TITLES` (comma-separated title
patterns) override the file when set. The folder ID is the last path segment of the Drive
folder's URL.

### Calendar attachments (Google Meet with Gemini)

Gemini notes and transcripts are Google Docs in each organizer's own "Meet Recordings"
folder, so a single shared Drive folder rarely holds all of them. Google Meet attaches each
document to its Calendar event instead, and the `calendar` source reads it from there:

1. List the event instances of `calendar_id` that started in the last `lookback_days`
   (`singleEvents=true`, every page).
2. Keep events whose `recurringEventId` is in `recurring_event_ids` or whose title contains
   any of `title_patterns` (case-insensitive). At least one filter is required.
3. Take every attached Google Doc (`fileId`, or the document ID in its `fileUrl`), read its
   Drive metadata, and download it when it is new or its `modifiedTime` advanced, with the
   same 10 MiB and UTF-8 checks as the Drive folder.

A document found in both the Drive folder and a Calendar event is fetched once. Attached
documents that Drive does not report as Google Docs, or that the account cannot read or
export (HTTP 403 or 404), are skipped, counted, and retried on the next run. With
`docs_api: true`, Google Docs are read through the Docs API with
`includeTabsContent=true` so every tab (Gemini's notes and transcript tabs) is kept, each
under a `# <tab title>` heading; when the Docs API answers 403 or 404, or its response
exceeds 10 MiB, the Drive plain-text export is used instead.

The Google account behind `DASH_ROADMAP_GOOGLE_ACCESS_TOKEN` must be able to read the team
calendar and the attached documents (for example, an invitee of the meetings). For the
`DashPM` bot, record the Google services with
`orca bot google-setup set --services calendar,files`. To check access by hand without
mutation rights, use `gog --readonly --enable-commands calendar,drive`.

### Drive search through Orca (Phase 1)

On the Orca host, the `orca` CLI already holds the Google sign-in (and refreshes it), so the
`drive_search` source needs no `DASH_ROADMAP_GOOGLE_ACCESS_TOKEN`:

1. Run `orca drive search <query> --limit 50 [--account <account>] --json` and read every
   result page (`--page <nextPageToken>`).
2. Keep files whose MIME type is in `mime_types`, whose name starts with `name_prefix`
   (case-insensitive, when set), and whose `modifiedAt` falls in the last `lookback_days`.
   Every file ID must be a single safe filename component.
3. For each new file, or one whose modification time advanced, run
   `orca drive read <file_id> [--account <account>] --json`, following `--offset
   <nextOffset>` pages; a repeated or backward offset, or more than 10 MiB of UTF-8 text in
   total, stops the read. Gemini notes come back as Markdown with the notes and
   transcript tabs.

The CLI runs `orca` (or the path in `ORCA_CLI_COMMAND`) with an exact argument list and no
shell, discards its stderr, and reports any failure as `orca_drive_error` without file names,
file IDs, or Orca's messages. The query must not start with `-`, because `orca` would read it
as an option. A file that another source also finds is fetched once. With `--dry-run` the
search still runs, but nothing is read or written.

### Source binding

`drive-cursor.json` is bound to the transcript source it was built from: the Drive folder
and a `source_fingerprint`, a SHA-256 of the folder ID, the calendar ID, the case-folded
title patterns, the recurring event IDs, and, with a `drive_search` block, its provider,
case-folded query, name prefix, and account plus its sorted MIME types (`lookback_days` and
`docs_api` are not part of it). After any of those change, `fetch-transcripts` refuses to run
(`drive_folder_mismatch` when the folder changed, `source_mismatch` otherwise) until a lead
reruns it with `--reset-cursor`; transcripts from the previous source are then ignored by
`drift` and the digest. Cursors written before calendar support count as bound to their
folder alone, so adding a `calendar` block also needs `--reset-cursor`.
`drift-report.json` records the folder and the fingerprint as well, so the digest omits a
report built from another source (with a warning) until `drift` runs again.

## 3. Credentials

| Variable | Used by | Notes |
| --- | --- | --- |
| `DASH_ROADMAP_GOOGLE_ACCESS_TOKEN` | `fetch-transcripts` | OAuth access token for an account that can read the transcript sources: `drive.readonly`, plus `calendar.readonly` for the `calendar` source and `documents.readonly` for `docs_api: true`. Tokens are short-lived; refresh before each run. Not needed for `drive_search`. |
| `ORCA_CLI_COMMAND` | `fetch-transcripts` | Optional path to the Orca CLI (defaults to `orca` on `PATH`). |
| `DASH_ROADMAP_DECISIONS_TOKEN` | `sync` | Required dedicated Decisions Register token. Requests use GET at the trusted `https://decisions.services.dash.org` origin. Without it, sync exits `3` and the card reads `Unknown`. |
| `DASH_ROADMAP_LLM_URL` | `drift` | HTTPS endpoint ending in `/chat/completions` (OpenAI-compatible) or `/v1/messages` (Anthropic). Plain HTTP is accepted only for a loopback host (`127.0.0.1`, `::1`, `localhost`), such as a local OpenAI-compatible proxy at `http://127.0.0.1:8318/v1/chat/completions`. |
| `DASH_ROADMAP_LLM_API_KEY` | `drift` | Key for a dedicated, isolated LLM API account. |
| `DASH_ROADMAP_LLM_MODEL` | `drift` | Environment-selected model name. Set to `gpt-6.2-sol` for DashPM. |
| `DASH_ROADMAP_LLM_TIMEOUT` | `drift` | Optional seconds to wait for the LLM reply, an integer from 10 to 600 (default 180). `drift` sends at most the 5 newest transcripts (50,000 characters in total) per request. |
| `DASH_ROADMAP_SLACK_BOT_TOKEN` | `digest --post-slack` | Bot token with `chat:write`, used only by the CLI to post the digest to `slack.channel_id`. |

Authenticate the GitHub CLI with read access to the configured repositories. The CLI never logs tokens or keys.

## 4. Slack app and “Who can ask”

1. In Slack app settings, give the approved DashPM app the bot scope `chat:write`.
   Install or reinstall it in the workspace to apply the scope. [Slack OAuth scopes](https://docs.slack.dev/reference/scopes/chat.write/).
2. Store its bot token as `DASH_ROADMAP_SLACK_BOT_TOKEN` in DashPM's private runtime
   environment or private secret configuration. Keep the token out of Git, logs and chat.
3. Invite the app to the approved channel for the current stage and set its channel ID
   in the private `slack.channel_id` binding. The pilot channel is `#pmtest`.
4. For inbound requests, link the DashPM Slack connector in Orca and configure **Who can
   ask** with the stage's sender allowlist.

## 5. Staged rollout

| Stage | Channel | Who can ask | Exit criteria |
| --- | --- | --- | --- |
| 1 | Ivan's private channel | Ivan only | Digests and drift findings are accurate for two weeks with no unverified content. |
| 2 | Private leads channel | Ivan, Balazs, Sam | Leads confirm the digest is useful; no safety incidents. |
| 3 | `#platform-internal` | Platform team (Slack user-ID RBAC) | Phase 2 hosted container is live (see below). |

Posting to the Stage 3 team channel requires explicit lead confirmation in
the current conversation.

## 6. Daily commands

Each cron step runs in a new shell. Use the approved checkout path, Orca
executable, loopback LLM URL, and private LLM key from the automation configuration.
Never open or print `slack.env` in an agent context. The shell sources it
directly for the two commands that need it.

```sh
set -a && . "$HOME/.dash-roadmap/slack.env" && set +a && \
  uv run --directory "$HOME/Projects/dashpay/roadmap" dash-roadmap sync --team platform --bot-safe

ORCA_CLI_COMMAND=/Applications/Orca.app/Contents/Resources/bin/orca \
  uv run --directory "$HOME/Projects/dashpay/roadmap" dash-roadmap fetch-transcripts --team platform --bot-safe

DASH_ROADMAP_LLM_URL=… DASH_ROADMAP_LLM_API_KEY=… DASH_ROADMAP_LLM_MODEL=gpt-6.2-sol \
  uv run --directory "$HOME/Projects/dashpay/roadmap" dash-roadmap drift --team platform --bot-safe

set -a && . "$HOME/.dash-roadmap/slack.env" && set +a && env -u DASH_ROADMAP_SLACK_CHANNEL_ID \
  uv run --directory "$HOME/Projects/dashpay/roadmap" dash-roadmap digest --team platform --include-drift --post-slack --bot-safe
```

| Step | Result | Bot action |
| --- | --- | --- |
| Environment | Could not load | Stop and report `environment_missing`. |
| Sync | `0` complete or `3` partial | Continue. A partial snapshot can include incomplete GitHub or PR Hygiene reads, an unread roadmap or decisions list, or a failed graph. Report the available counts and `register_available`. |
| Sync | `1` or `2` | Stop and report the code. No post. |
| Fetch transcripts | Nonzero | Record the code and continue with already mirrored transcripts. |
| Drift | Nonzero | Record the code and continue. The digest reports standup notes unavailable when its snapshot has no matching verified report. |
| Digest | `delivery_already_attempted` | Report that today's UTC delivery was already attempted. This is expected for a repeat run. |
| Digest | Other nonzero result | Report the delivery codes and whether Slack accepted the parent when known. Never retry. |

The 15:10 Bangkok schedule runs at 08:10 UTC. Run a cutover test in the bot's
automation context between 07:00 Bangkok and the next scheduled run, and only
after confirming that the same UTC date has neither a delivery marker nor an
earlier successful post. Install the matching checkout, bot rules, skill, and
automation together. Keep a private backup of all four for rollback. If an
attempt was recorded, wait for a later UTC date before resuming a rollback.

### What the bot reports during missing inputs

| Situation | Report |
| --- | --- |
| PR Hygiene expired, stale, mixed, or incomplete | Card verdict `Unknown`. The card can still show register work and GitHub state. PR stage and lateness are masked. |
| Roadmap unread, decisions read | Card verdict `Unknown`. Decisions blocking release PRs can still surface. If hygiene is good, approver conflicts can also surface. |
| Roadmap unread and hygiene expired, decisions read | Card verdict `Unknown`. Only eligible blocking decisions and available standup signals can surface. |
| Register token absent or expired | Report `register_available: false` and card verdict `Unknown`. The card can still verify standup signals and omits PR advice based on unread decisions. |
| Decisions unread, roadmap read | Card verdict `Unknown`. Epics and gates can still be shown. Unread holds have IDs only. |
| Questions unread | The freshness line names questions. The card suppresses answer and close-out actions. The verdict rule is unchanged. |
| Expectations unread | The freshness line names expectations. A past active blocking gate with open epics becomes uncertain and the verdict is `Unknown`. Actions based on the uncertain date are suppressed. |
| GitHub repository unread | Card verdict `Unknown`. The card can still show supported register actions and standup signals. |
| QA summary missing, invalid, or older than `max_age_hours` | The card heading reads `QA data unavailable`. The verdict, actions, and exit codes do not change. |

### Bot-safe output

`--bot-safe` success includes `ok: true`. The command-specific fields are:

- `sync` emits `team`, `status`, `open_prs`, `unknown_prs`,
  `github_read_errors`, `release_prs`, `pr_hygiene_code`,
  `pr_hygiene_age_minutes`, `register_available`, `graph_epics`, `graph_prs`,
  `graph_linked_prs`, `gates_overdue`, `actions_p0`, `actions_p1`, and
  `actions_p2`.
- `pr_hygiene_code` is `null` when PR Hygiene is usable. Otherwise it is
  `expired`, `stale`, `mixed`, `missing_prs`, or `unavailable`, and it says why
  `unknown_prs` is high: with `expired`, the whole feed or a repository is older
  than `max_snapshot_age_hours`, not missing those PRs.
  `pr_hygiene_age_minutes` is the age of its oldest timestamp, or `null`.
- `graph_linked_prs` counts open release PRs linked to an epic; compare it with
  `release_prs`. `graph_prs` also counts merged and closed PRs.
- `fetch-transcripts` emits `team`, `status`, `dry_run`, `listed`,
  `already_processed`, `fetched`, `would_fetch`, `skipped`, `skipped_stubs`,
  `calendar_events`, `calendar_docs`, `search_files`, and `last_modified_time`.
- `drift` emits `team`, `status`, `dry_run`, `written`, `findings`,
  `rejected_findings`, and `annotations_dropped`.
- `digest` emits `team`, `card`, `status`, `verdict`, `gates_overdue`,
  `epics_open`, `actions_p0`, `actions_p1`, `actions_p2`, `signals`,
  `signals_rejected`, and `warnings_count`. Once Slack accepts the parent,
  delivery also includes `channel_redacted`, `ts`, `chars`, `main_posted`,
  `evidence_attempted`, `evidence_posted`, and `evidence_chunks_posted`.
  A card without Proof replies has both evidence flags false. A reply failure
  sets `ok: false` and `error_code: slack_reply_failed`.

Other errors emit `ok: false` and a fixed `error_code`. Stderr stays empty.

### Offline operator preview

Use an explicit isolated root containing a version 2 snapshot and any copied
drift report, transcript cursor, and transcripts. Preview rendering uses the
snapshot time and re-verifies citations locally.

```sh
uv run dash-roadmap digest --team platform --state-dir /tmp/dash-roadmap-preview --include-drift \
  --slack-blocks-file latest-slack-blocks.json --preview-html latest-preview.html
```

The JSON holds the native `parent` and `replies` payloads. The HTML displays
the same card and Proof thread. Operators open these artifacts themselves.
The CLI accepts only native Slack delivery and the supported offline outputs.
Human terminal output is also available through plain `digest` and `show`.

## 7. Security and isolation boundary

Be precise about what actually isolates the bot.

**Enforced by the Orca runtime (Phase 1):**

1. A dedicated bot folder workspace with no other repositories attached, and
   `hostMcpServers: false`.
2. A separate Slack connector plus the **Who can ask** sender allowlist (Stage 1: Ivan
   only; Stage 2: Ivan, Balazs, and Sam only).

**Not OS-isolated in Phase 1:**

- An Orca bot on the Shumadesk host runs under Ivan's local macOS user with host file and
  shell tools. `SOUL.md` rules are prompt-layer guidance; they cannot stop a successful
  prompt injection from untrusted PR titles, issue comments, Slack messages, or
  transcripts.
- Containerizing only one tool while the agent keeps host shell, file, and mutation
  tools does not isolate the host.

**Containment this repository provides, required even in Stages 1 and 2:**

1. Raw GitHub and Drive text never goes into a host-enabled LLM session. The
   deterministic CLI fetches, escapes, renders, and posts it; the bot sees only exit
   codes, fixed status codes, booleans, validated refs, and integer counts. The CLI
   publishes through Slack and returns only validated delivery coordinates.
2. `dash-roadmap drift` sends untrusted text only to a data-only HTTP LLM API: no tool
   definitions, no shell, no filesystem, with the data wrapped in
   `<untrusted_github_state>`, `<untrusted_register>`, and `<untrusted_transcript>` blocks that carry a random
   per-request boundary. Responses containing tool calls are rejected.
3. Every drift finding must cite the current snapshot (`pr_key`, `stage`, `age_hours`)
   or a hashed local transcript (`transcript_sha256`, `speaker`, verbatim `quote`).
   Findings with any failing citation are dropped and recorded with the reason, and the
   digest re-verifies stored findings before rendering them.
4. The quote and transcript hash are checked exactly. A speaker counts as evidence
   only when the cited quote is unique and belongs to the given speaker label.

**Before Stage 3 (`#platform-internal`):** migrate to the Phase 2 hosted container
(`dashpay/infra` on AWS, non-root `uid 65532`, scoped GitHub App token, Slack user-ID
RBAC, dedicated LLM API account). Phase 2 reuses this CLI, its schemas, and the skills
unchanged.
