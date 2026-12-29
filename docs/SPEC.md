# Dash Roadmap Manager architecture and data contracts

## 1. Sources and boundaries

The Decisions Register supplies epics, decisions, questions, and expectations.
GitHub supplies open PRs and their closing issue references. PR Hygiene supplies
stage, lateness, review requests, and objectors. The CLI reads all three.
The QA dashboard supplies test result counts, which are informational only.
Local commands publish snapshots and verified findings, and the digest can
deliver them to a configured Slack channel.

### 1.3 Roadmap source

GitHub Project #3 is retired as a roadmap source. PR Status is where people
maintain the roadmap. A GitHub PR joins an epic through register membership or
by closing an issue in the epic. The release overlay maps gate dates and epic IDs.

## 2. Runtime state

Each team has a directory under `$DASH_ROADMAP_STATE_DIR/teams/<team>/`.
Use `--state-dir` to override the root. The default is `~/.dash-roadmap`.
The state directory must be outside a Git checkout. The state guard uses
no-follow file operations and atomic replacement. Every file below is runtime
data and stays outside Git.

| File or directory | Contents |
| --- | --- |
| `local.yml` | Private Slack and transcript source bindings. |
| `roadmap-state.json` | Current snapshot, schema version 2. |
| `graph-history/` | Schema version 1 UTC daily files with independent graph baselines, action-day counts, and last successful roadmap read. Retain 30. |
| `delivery/` | Daily UTC attempt markers with a timestamp and outcome. Retain 30. |
| `history/` | Retired runtime archive. The CLI leaves existing files alone. |
| `sync.lock` | Serializes snapshot publication and the daily delivery claim. |
| `drive-cursor.json`, `transcripts/` | Source cursor and verified local transcript bytes. |
| `drift-report.json` | Source-bound, snapshot-bound drift verification results. |

`show` uses a separate developer root. It defaults to `~/.dash-roadmap-dev`,
accepts `DASH_ROADMAP_DEV_STATE_DIR` or `--state-dir`, and refuses the default
bot root.

## 3. Team configuration

### 3.1 `teams/<team>/config.yml`

Schema version 1. The file identifies the `team` and `display_name`. The
`github` mapping contains `org`, `primary_repo`, and a `repos` list.
Each repo declares `name`, `tracked_branches`, and `milestone_prefixes`.

The `pr_hygiene` mapping declares the service `base_url` and `dashboard_url`.
It accepts `max_snapshot_age_hours` (default 3), `max_missing_prs_abs`
(default 10), and `max_missing_prs_pct` (default 10). The `decisions` mapping
accepts `enabled` and `base_url`. The CLI uses a trusted HTTPS origin for the
register and the `DASH_ROADMAP_DECISIONS_TOKEN` environment variable.

### 3.2 `teams/<team>/releases.yml`

Schema version 1. `active_release` chooses a release by its `id` and
`active_gates` lists the relevant gate names from that release. Each release
declares its GitHub milestone, branches, theme, target date, gates, and
optional protocol. The active release has a `lead` GitHub login. Each gate
declares a name, date, blocking flag, display label, and its register epic IDs
(`R-n`). Unknown dates are null. The Platform 5.2 release target is
`2027-01-15`.

A release may declare `qa` with an HTTPS `url` and `max_age_hours`. The URL is
the `qa-summary.json` that `dashpay/qa-dashboard-site` publishes: schema version
1, testnet, with the contract ID, release, newest prerelease tag, and integer
`cases`, `recorded`, `pass`, `fail`, `blocked`, and `skipped` counts per app and
in total. `family_latest` counts the latest result on the current release
family, and `newest_prerelease_only` the latest result on that prerelease's
builds. Sync accepts only these fields, so no chain text enters the snapshot,
and refuses a summary of another release or a response over 64 KiB. The card
heading shows one QA line across all apps. A missing, invalid, or too old
summary reads `QA data unavailable`. QA never changes the verdict, actions, or
exit codes.

### 3.3 Private `local.yml`

Schema version 1 contains the team and private bindings for `slack`, `drive`,
`calendar`, and `drive_search`. Store credentials in the environment.
[Private configuration template](DASHPM_SETUP.md#2-private-bindings-localyml)

## 4. Snapshot, graph, actions, and card

### 4.1 Sync and complete reads

`sync` reads GitHub using REST GET or GraphQL queries sent to the GitHub
GraphQL endpoint. It refuses GraphQL mutations and subscriptions before invoking
the transport. Every open-PR page and nested closing-issue page must be read
completely. An incomplete collection drops that repository's entire PR read.
Register lists have independent completeness checks.

The version 2 snapshot records `team`, `active_release`, `generated_at`,
`sync_started_at`, `pr_hygiene`, `github_read_errors`, `totals`, `graph`, and,
when the active release has a `qa` block, `qa`.
`generated_at` is stamped after GitHub and PR Hygiene are read, and the hygiene
age limit applies at that time. The totals are
`open_prs`, `unknown_prs` (no hygiene row), `release_prs`, and
`release_prs_linked`. Open PRs in completely read configured repositories
form the denominator for the missing-hygiene check. A run exceeds the limit
when missing rows exceed the absolute limit or, with a nonzero denominator,
exceed the percentage limit. The snapshot always records the boolean
`missing_prs_exceeded`.

Sync publishes under `sync.lock` and refuses to overwrite a snapshot whose sync
started at the same time or later. It returns `3` after publishing if GitHub or hygiene is incomplete,
the enabled register's roadmap or decisions endpoint is unread, or graph
construction fails. Successful complete runs return `0`. Unsafe paths and
invalid config return `2`. Other fatal errors return `1`.

### 4.2 Graph and ranked actions

The schema version 1 graph links epics, PRs, issues, decisions, questions,
and expectations by their canonical IDs. It records coverage for all six
sources and the state of each gate. GitHub is authoritative for current open
PRs in fully read repositories. Absence from the open list does not establish
a merge. A stale graph projects unread gates and empty nodes for delivery.
An expired hygiene feed masks PR stages and actions that depend on them.

Actions use only the sources each kind requires. They are grouped and ranked
into P0, P1, and P2. A day count advances from the newest prior valid action-day
entry when the needed sources are complete. Changes are measured against a
comparable graph baseline from an earlier UTC day when one exists. A cold
start has no baseline and qualifying actions start at day 1.

### 4.3 Digest and delivery

`digest` builds the native Slack card from the effective graph, with a gate
table, ranked actions, source coverage, and a Proof thread for displayed
standup evidence. Slack text is escaped and every payload is checked against
Block Kit limits before delivery. Offline artifact mode writes native payload
JSON or an HTML preview, using the captured snapshot time to render.

`--post-slack` claims `delivery/<UTC date>.json` under `sync.lock` after all
payloads pass validation and before the first Slack request. The marker records
`attempted_at` and an `outcome` of `delivered`, `partial`, or `uncertain`.
A claim for the same date returns `delivery_already_attempted` and exits `1`.
The CLI retains the claim after any Slack result. Offline and summary-only
runs do not access the delivery directory.

## 5. Layer B — Direct Google Drive Transcripts, Drift Analyzer & `DashPM` Orca Bot

- **Dedicated Orca Bot (`DashPM`, `bot:848bd23c-d83e-4241-a5d7-2b02670638e7`):** Isolated `SOUL.md`, `MEMORY.md`, skills, and automations (`hostMcpServers: false`, zero inherited MCP tools). Keeps `bot:Dasha` strictly Ivan's personal assistant.
- **Strictly English-Only Policy:** `DashPM` MUST communicate **only in English** across all surfaces (Slack, GitHub, Orca chats) — never Russian.
- **Honest Security & Isolation Boundary (OS/Runtime vs. Prompt Layer):**
  - *What Orca enforces at the runtime layer (Phase 1):*
    1. Dedicated bot folder workspace (no other repos attached) and `hostMcpServers: false`.
    2. Separate Slack connector + Orca's **"Who can ask"** sender allowlist (Stage 1: Ivan only; Stage 2: Ivan + Balazs + Sam only).
  - *What is NOT OS-isolated in Phase 1 (critical honest boundary):*
    - An Orca `antigravity` bot on Shumadesk runs under Ivan's local macOS UID (`ivanshumkov`) with host file/shell tools. Prompt-layer `SOUL.md` rules alone cannot stop a successful adversarial prompt injection from untrusted GitHub PR titles, issue comments, Slack messages, or transcripts.
    - **Containerizing only an MCP tool while leaving the agent host shell/file/mutation tools enabled does NOT isolate the host.**
  - *Required containment before ingesting untrusted external data (applies even in Stages 1–2!):*
    1. **Bar untrusted GitHub and Drive text from host-enabled agents:** Even in Stages 1–2, do NOT feed raw untrusted GitHub PR titles/bodies, issue comments, or Drive transcripts into a host-privileged LLM session that has host shell/file/mutation tools on Shumadesk.
    2. **Safe Stage 1–2 path on Shumadesk:** Deterministic `dash-roadmap` CLI handles all GitHub/PR Hygiene/Drive syncing, escaping, and Slack digest posting without passing untrusted text into a host-enabled LLM. Any LLM-based transcript extraction or interactive drift Q&A over untrusted external text MUST run inside an isolated runtime where host shell, host filesystem, and direct mutation tools are denied (e.g. a non-root container / sandboxed LLM API worker with zero access to Ivan's Mac, CLIProxy, or personal bots — which is also the exact Phase 2 production model).
    3. **Before Stage 3 (whole team `#platform-internal`):** Complete migration to **Phase 2 hosted AWS container** (`dashpay/infra`, `uid 65532`, scoped GitHub App token, strict Slack user-ID RBAC).
- **Direct Google Drive Fetch (`drive-transcripts`):**
  - Reads `drive.folder_id` from `$DASH_ROADMAP_STATE_DIR/teams/<team>/local.yml`.
  - Validates every fetched Drive file ID (`^[A-Za-z0-9._-]+$`) before writing into `$DASH_ROADMAP_STATE_DIR/teams/<team>/transcripts/` via `state_guard.py` (no-follow atomic `dir_fd` write).
  - Tracks incremental `modifiedTime` + processed file IDs + SHA-256 content hashes in `drive-cursor.json`.
- **Google Calendar attachment discovery (Google Meet with Gemini):**
  - Gemini notes/transcripts are Google Docs owned by each organizer and attached to the Calendar event (`event.attachments[]`), so `fetch-transcripts` can use a `calendar` source instead of, or together with, the Drive folder.
  - Lists `calendars/{calendarId}/events?singleEvents=true&orderBy=startTime` for the last `lookback_days` across every `nextPageToken` (repeated tokens, duplicate events, and truncated bodies abort the run), keeps events whose `recurringEventId` is allowlisted or whose title contains a `title_patterns` entry, and takes attached Google Docs by `fileId` or the document ID in `fileUrl` (validated like every Drive file ID).
  - Reads each document's Drive metadata (`files/{fileId}?fields=id,name,mimeType,modifiedTime,size&supportsAllDrives=true`) and re-fetches it when `modifiedTime` advances; downloads use the Drive export with the same `Content-Length`, 10 MiB, and UTF-8 checks. Documents found in both sources are fetched once; documents the account cannot open (403/404) are skipped.
  - Optional `docs_api: true` reads `documents/{fileId}?includeTabsContent=true` and walks `tabs[]`/`childTabs[]` to keep every tab (notes and transcript), falling back to the Drive export on 403/404 or an oversized response.
  - `drive-cursor.json` and `drift-report.json` record a `source_fingerprint` (SHA-256 of the canonical folder ID, calendar ID, sorted case-folded title patterns, and sorted recurring event IDs). A mismatch aborts `fetch-transcripts` (`source_mismatch`) until `--reset-cursor`, and makes `drift` refuse and `digest --include-drift` omit findings from another source. Legacy cursors and reports without a fingerprint are bound to their Drive folder alone.
- **Verified Evidence-Grounded Drift Analyzer (`roadmap-drift`):**
  - Produces `$DASH_ROADMAP_STATE_DIR/teams/<team>/drift-report.json` (`schema_version: 1`).
  - `about` references graph nodes by ID. Optional `supports` references an emitted action and requires transcript evidence anchored to that action. The prompt projects PRs and epics from the effective graph.
  - **Deterministic Citation Verifier (runs before rendering/posting):** Every finding (`on_plan | slipping | blocked | off_plan | scope_shift`) MUST contain a **non-empty** `citations[]` array of typed citations (`type: "snapshot"` or `type: "transcript"`), and EVERY citation MUST pass hard verification:
    - **Snapshot citations (`type: "snapshot"`):** `pr_key`, `stage`, and `age_hours` (computed as `floor((snapshot.generated_at - pr.hygiene.since) / 3600)` when present, else `null`) MUST match the PR in the effective `graph.prs` of the current team snapshot. A masked or unavailable hygiene stage cannot be cited.
    - **Transcript citations (`type: "transcript"`):** `transcript_file_id`, `transcript_sha256`, non-empty `speaker`, and **non-empty exact verbatim substring span** (`quote` + byte/char span verified present verbatim inside the hashed local transcript file) MUST match before the finding is accepted. Any unverified or empty-citation finding is dropped and logged as a verification error.

---

## 6. Layer C — PR Hygiene Priority Integration (`dashpay/stale_prs_are_bad`)

Aligned with sibling track `dashboard` (`msg_a748a33a1a00`):
- **Branch base:** `origin/master` at `0692c22` or later (no overlapping edits; `#170` deployed, `#144` touches only `policies/rust-dashcore.json`).
- **Schema v1 wire contract (matching `PrOut.milestone`):**
  - Add optional `priority: Option<Option<Priority>>` (`critical | high | medium | low`): lowercase enum string when observed, explicit `null` for a complete label read with no match, field **absent** for old snapshots, engine-only rows without GitHub facts, or unknown priority.
  - Populate both dashboard row builders from `PrFacts`.
- **Complete label read (`src/fetcher.rs`):**
  - Add `pageInfo { hasNextPage }` to `labels(first: 20)` in `PR_LIST_QUERY`.
  - Pick highest exact matching label (`priority: critical` > `priority: high` > `priority: medium` > `priority: low`) on a complete read (`hasNextPage == false`).
  - On an incomplete read (`hasNextPage == true`): treat priority as **unknown** (`None`, field absent) unless `priority: critical` is already visible (highest possible priority cannot be superseded) or remainder pages are fetched.
  - Exercise the fitted 1 MiB publication path (`#165`) with `priority` present.
- **Service API & Dashboard UI:**
  - `service/src/api.rs`: add typed optional `priority` query param to `/api/v1/prs` (`deny_unknown_fields` preserved; `AND`ed with existing filters; HTTP `400` on invalid values).
  - `site/js/state.js` & `site/js/filters.js`: add hash-route/client-side `priority` filter + compact priority badge; verify both service-backed and static views.
- **Slack Digest (`service/src/slack.rs`):**
  - Prefix fixed `[critical]` marker in the existing PR title for personal Blocks, accessible/plain text, and team digest.
  - Preserve oldest-first selection, 3 visible PRs per queue, stack layers, independent overflow, and all existing formatter budgets (50 blocks incl. children, 10 children/container, 3000 chars/text, 3900 accessible, 40000 combined). Zero extra Slack blocks or policy/slot changes.

---

## 7. Future Phases (Out of 2–3 Day MVP Scope)

- **Phase 2 (Hosted Team Bot):** Migrate `DashPM` from Orca bot to a hosted container (`dashpay/infra` AWS, non-root `uid 65532`, Slack Socket Mode, scoped GitHub App, Slack user-ID RBAC, interactive Approve/Dismiss mutation buttons, dedicated LLM API). Reuses 100% of `dashpay/roadmap` CLI, schemas, and skills.
- **Phase 4 (Multi-Team Expansion):** Onboard **Dash Core** (`teams/core/`: `dashpay/dash`, Project #1 `Core Dev Backlog`, Core 25.0/25.1 PQAI gates) and **Mobile** (`teams/mobile/`: iOS/Android wallet repos) using the exact same `teams/<team>/` config, per-repo branch/milestone lists, and state schema with zero rewrite.
