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
  # orca_target: "REPLACE_WITH_SLACK_ORCA_TARGET"  # optional Orca-format delivery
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
| `ORCA_CLI_COMMAND` | `fetch-transcripts`, `digest --post-orca-slack` | Optional path to the Orca CLI (defaults to `orca` on `PATH`). |
| `DASH_ROADMAP_SLACK_ORCA_TARGET` | `digest --post-orca-slack` | Optional private override for `slack.orca_target`. Use `slack:<workspace-id>:<channel-id>`. |
| `DASH_ROADMAP_DECISIONS_TOKEN` | `sync` | Optional read-only Decisions token. Requests use GET at the pinned `https://decisions.services.dash.org` origin. Without it, the digest shows `Blocking decisions · Register status unavailable`. |
| `DASH_ROADMAP_LLM_URL` | `drift` | HTTPS endpoint ending in `/chat/completions` (OpenAI-compatible) or `/v1/messages` (Anthropic). Plain HTTP is accepted only for a loopback host (`127.0.0.1`, `::1`, `localhost`), such as a local OpenAI-compatible proxy at `http://127.0.0.1:8318/v1/chat/completions`. |
| `DASH_ROADMAP_LLM_API_KEY` | `drift` | Key for a dedicated, isolated LLM API account. |
| `DASH_ROADMAP_LLM_MODEL` | `drift` | Environment-selected model name. Set to `gpt-6.2-sol` for DashPM. |
| `DASH_ROADMAP_LLM_TIMEOUT` | `drift` | Optional seconds to wait for the LLM reply, an integer from 10 to 600 (default 180). `drift` sends at most the 5 newest transcripts (50,000 characters in total) per request. |
| `DASH_ROADMAP_SLACK_BOT_TOKEN` | `digest --post-slack` | Bot token with `chat:write`, used only by the CLI to post the digest to `slack.channel_id`. |

`gh auth` with `read:project` covers `sync`. The CLI never logs tokens or keys.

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

The bot never runs `bootstrap`, `sync --sync-project`, or `--apply` commands; leads run
those in their own terminal. Using `digest --post-orca-slack` or `digest --post-slack`
in the Stage 3 team channel requires explicit lead confirmation in the current conversation.

## 6. Daily commands

### Phase 1 with Orca

Orca supplies Google access for a configured `drive_search` source. The tool-less LLM
endpoint serves `drift`. DashPM delivers through Slack's `chat.postMessage` API.

```sh
uv run dash-roadmap sync --team platform --bot-safe
uv run dash-roadmap fetch-transcripts --team platform --bot-safe
uv run dash-roadmap drift --team platform --bot-safe
uv run dash-roadmap digest --team platform --include-drift --post-slack --bot-safe
```

The CLI posts a native gate table and three independent collapsible disclosures. It then
threads the verified findings, complete meeting excerpts, transcript proofs, and PR
observations beneath the returned Slack timestamp. The CLI validates the parent and every
reply before posting. The bot never invokes `orca slack post` or `decide` directly
and never reads `outbox/`, `history/`, or card, evidence, and preview files. If delivery
is partial or uncertain, report it before considering another post.

### Offline operator preview

Use an explicit temporary state root containing copies of the team's snapshot, drift
report, Drive cursor, and transcript files. The preview uses the copied cursor's source
identity and re-verifies citations locally. It refuses the live state root, bot-safe mode,
and posting flags.

```sh
uv run dash-roadmap digest --team platform --state-dir /tmp/dash-roadmap-preview --include-drift \
  --slack-blocks-file latest-slack-blocks.json
```

Open `teams/platform/latest-slack-blocks.json` under the temporary root. The `parent` and
`replies` contain the native Block Kit payloads. Delivery binds the channel and the parent
timestamp. The optional Orca-format tools `--card-file`, `--preview-html`, and
`--post-orca-slack` use Orca's card format.
To enrich a legacy snapshot offline, place a private `preview-decisions.json` in the copied
team directory with `fetched_at`, the Decisions API's `items` array, and the roadmap
endpoint's response in `roadmap`. The CLI re-derives snapshot signals in memory.

`--bot-safe` makes every `dash-roadmap` command print a single JSON object with fixed codes and integer
counts, keep stderr empty, and report failures only as
`{"ok": false, "error_code": "<code>"}`. It refuses commands that would print untrusted
text (plain `digest`, `bootstrap`, `sync --sync-project`). Argument errors become
`invalid_arguments`, and any unexpected failure becomes `unexpected_error`, so no usage
text or traceback ever reaches the bot.

| Exit code | Meaning | Bot action |
| --- | --- | --- |
| `0` | Success | Continue. |
| `3` | `sync` wrote a snapshot, but GitHub reads were incomplete or PR Hygiene data was unavailable, stale, expired, mixed, or missing PRs | Continue; the digest carries the warning. |
| `1` | Failure; `sync` wrote no new snapshot | Stop. Do not post to Slack. Report the `error_code`. |
| `2` | Unsafe state path, invalid configuration or arguments, or unsupported `--bot-safe` command | Stop and report the `error_code`. |

`--summary-only` prints `team`, `status`, `open_prs`, `linked_prs`, `unmapped_prs`,
`unknown_prs`, `epics_done`, `epics_total`, `drift_verified_count`,
`drift_rejected_count`, and `warnings_count`. PR totals come from the `totals` that
`sync` records over all open PRs; older snapshots without them report
`tracked_open_prs` instead of `open_prs`. `--post-slack` sends the escaped digest
straight from the CLI to Slack (`parse: "none"`, no link names, no unfurls). Once Slack
accepts the parent, stdout includes `ok`, `channel_redacted`, `ts`, `chars`,
`main_posted`, `evidence_attempted`, `evidence_posted`, and `evidence_chunks_posted`.
A reply failure also sets `error_code` to `slack_reply_failed`.

Full digest text and drift details are for humans: read them in Slack, or run
`digest --include-drift` (optionally `--format markdown`) and
`drift --input-report <file> --dry-run` in your own terminal.
`fetch-transcripts --dry-run` counts the files that would be downloaded without changing
the cursor (it still lists Calendar events, reads Drive metadata, and runs the Drive
search). With a `calendar` source, `fetch-transcripts` also prints `calendar_events`
(matched events) and `calendar_docs` (attached documents outside the Drive folder); with a
`drive_search` source it prints `search_files` (matching files no other source found).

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
   captures the Orca Slack output and returns only validated delivery coordinates.
2. `dash-roadmap drift` sends untrusted text only to a data-only HTTP LLM API: no tool
   definitions, no shell, no filesystem, with the data wrapped in
   `<untrusted_github_state>` and `<untrusted_transcript>` blocks that carry a random
   per-request boundary. Responses containing tool calls are rejected.
3. Every drift finding must cite the current snapshot (`pr_key`, `stage`, `age_hours`)
   or a hashed local transcript (`transcript_sha256`, `speaker`, verbatim `quote`).
   Findings with any failing citation are dropped and recorded with the reason, and the
   digest re-verifies stored findings before rendering them.
4. Speaker attribution is checked only for presence; the quote and transcript hash are
   checked exactly.

**Before Stage 3 (`#platform-internal`):** migrate to the Phase 2 hosted container
(`dashpay/infra` on AWS, non-root `uid 65532`, scoped GitHub App token, Slack user-ID
RBAC, dedicated LLM API account). Phase 2 reuses this CLI, its schemas, and the skills
unchanged.
