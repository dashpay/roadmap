# DashPM setup guide

`DashPM` is the dedicated Orca bot that runs the `dash-roadmap` CLI for a team and
reports roadmap status, meeting drift, and digests to team leads. This guide covers
the Platform rollout. The bot's rules live in [`skills/dashpm/SOUL.md`](../skills/dashpm/SOUL.md)
and its playbook in [`skills/dashpm/roadmap-ops/SKILL.md`](../skills/dashpm/roadmap-ops/SKILL.md).

Everything in this repository is public. Real Slack channel IDs, Slack user IDs, Google
Drive folder IDs, tokens, and API keys go only into the private state directory or the
bot's environment, never into Git.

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
drive:
  folder_id: "REPLACE_WITH_DRIVE_FOLDER_ID"
  account_hint: "REPLACE_WITH_WORKSPACE_EMAIL"
```

`DASH_ROADMAP_DRIVE_FOLDER_ID` and `DASH_ROADMAP_SLACK_CHANNEL_ID` override the file
when set. The folder ID is the last path segment of the Drive folder's URL.

`drive-cursor.json` is bound to the folder it was built from. After changing the
folder, `fetch-transcripts` refuses to run until a lead reruns it with
`--reset-cursor`; transcripts from the previous folder are then ignored by `drift`
and the digest. `drift-report.json` also records its folder, so the digest omits a
report built from another folder (with a warning) until `drift` runs again.

## 3. Credentials

| Variable | Used by | Notes |
| --- | --- | --- |
| `DASH_ROADMAP_GOOGLE_ACCESS_TOKEN` | `fetch-transcripts` | OAuth access token with the `drive.readonly` scope for an account that can read the transcript folder. Tokens are short-lived; refresh before each run. |
| `DASH_ROADMAP_LLM_URL` | `drift` | HTTPS endpoint ending in `/chat/completions` (OpenAI-compatible) or `/v1/messages` (Anthropic). |
| `DASH_ROADMAP_LLM_API_KEY` | `drift` | Key for a dedicated, isolated LLM API account. |
| `DASH_ROADMAP_LLM_MODEL` | `drift` | Model name sent with each request. |
| `DASH_ROADMAP_SLACK_BOT_TOKEN` | `digest --post-slack` | Bot token with `chat:write`, used only by the CLI to post the digest to `slack.channel_id`. |

`gh auth` with `read:project` covers `sync`. The CLI never logs tokens or keys.

## 4. Slack connector and "Who can ask"

1. Add a Slack connector to the `DashPM` bot only. Do not reuse a personal bot's
   connector.
2. Invite the bot to exactly the channel for the current stage.
3. Set Orca's **Who can ask** sender allowlist for the bot to the people listed for the
   current stage. Messages from anyone else are ignored at the runtime layer.

## 5. Staged rollout

| Stage | Channel | Who can ask | Exit criteria |
| --- | --- | --- | --- |
| 1 | Ivan's private channel | Ivan only | Digests and drift findings are accurate for two weeks with no unverified content. |
| 2 | Private leads channel | Ivan, Balazs, Sam | Leads confirm the digest is useful; no safety incidents. |
| 3 | `#platform-internal` | Platform team (Slack user-ID RBAC) | Phase 2 hosted container is live (see below). |

The bot never runs `bootstrap`, `sync --sync-project`, or `--apply` commands; leads run
those in their own terminal. Posting to the Stage 3 team channel requires explicit lead
confirmation in the conversation.

## 6. Daily commands

The bot runs only commands whose output is an exit code, fixed status codes, or integer
counts:

```sh
uv run dash-roadmap sync --team platform --bot-safe
uv run dash-roadmap fetch-transcripts --team platform --bot-safe
uv run dash-roadmap drift --team platform --bot-safe
uv run dash-roadmap digest --team platform --include-drift --summary-only --bot-safe
uv run dash-roadmap digest --team platform --include-drift --post-slack --bot-safe
```

`--bot-safe` makes every command print a single JSON object with fixed codes and integer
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
straight from the CLI to Slack (`parse: "none"`, no link names, no unfurls) and prints
only `ok`, `channel_redacted`, `ts`, and `chars`.

Full digest text and drift details are for humans: read them in Slack, or run
`digest --include-drift` (optionally `--format markdown`) and
`drift --input-report <file> --dry-run` in your own terminal.
`fetch-transcripts --dry-run` counts the files that would be downloaded without changing
the cursor.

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
   codes, fixed status codes, and integer counts (`--summary-only`, `--post-slack`,
   and the count-only output of `fetch-transcripts` and `drift`).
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
