# Dash Roadmap & Delivery Manager — Architecture & Data-Contract Spec

> **Status:** Block 0 Spec v2 (addresses GPT-6.3 Astra round-1 P0/P1 findings + `dashboard` track Layer C contract)
> **Repository:** `dashpay/roadmap` (PUBLIC — code, release configs, skills, docs only)
> **MVP Scope:** `platform` team only (Layers A → B → C). Multi-team expansion (`core`, `mobile`) is **Phase 4**, supported structurally from Day 1 via the `team` dimension.

---

## 1. Core Principles & Boundaries

1. **Multi-Team Schema from Day 1 (`team` dimension):**
   - Every config file, CLI invocation (`--team <id>`), state directory, and JSON schema is keyed by `team` (`teams/platform/...` now; `teams/core/...` and `teams/mobile/...` in Phase 4 with zero schema rewrite).
   - Team IDs MUST match `^[a-z0-9][a-z0-9-]{0,31}$`. Any path separator, `..`, uppercase, or non-matching ID is rejected before any path join.
   - MVP implements **only** `teams/platform`. Do not add Core or Mobile data/scripts in Layers A–C.
2. **Strict Public-Repo Hygiene (Zero Runtime State, Transcripts, or Private IDs in Git):**
   - `dashpay/roadmap` is **PUBLIC**. It stores ONLY source code, public release configs, bot skills/prompts, tests, and documentation.
   - **Never committed to git:** `roadmap-state.json`, `history/`, `summaries/`, `backups/`, `drive-cursor.json`, `transcripts/`, `drift-report.json`, `local.yml`, private Slack channel IDs (Stage 1/2 channels), Google Drive folder IDs, Google Calendar IDs, Google Docs links, email addresses, `.sqlite*`, `.bak`, or credentials.
   - All runtime state and private bindings live outside any git repository under `$DASH_ROADMAP_STATE_DIR/teams/<team>/` (default: `~/.dash-roadmap/teams/<team>/`, inside `DashPM`'s managed folder).
   - **Hard filesystem guard (`state_guard.py`):**
     - Validates `team` (`^[a-z0-9][a-z0-9-]{0,31}$`) and every relative filename/file-ID component (`^[A-Za-z0-9._-]+$`, rejecting `.` and `..`) before path resolution.
     - Confines every read/write strictly within `<state_root>/teams/<team>/` (`target.is_relative_to(team_root)`).
     - **Refuses symlinks & nested git checkouts at EVERY level:** checks EVERY ancestor and target parent directory (including subdirectories such as `transcripts/`, `backups/`, `history/`, `summaries/`) for `.git` (file or directory) so a nested checkout inside state directories cannot be written to. Walks directory components with `O_RDONLY | O_DIRECTORY | O_NOFOLLOW` handles (`dir_fd`) and keeps directory FDs open through temp-file creation and atomic rename (`os.replace(..., src_dir_fd=..., dst_dir_fd=...)`).
     - **Atomic no-follow writes:** temporary files are created inside the verified parent `dir_fd` with `0o600` permissions and `O_CREAT | O_EXCL | O_NOFOLLOW`, `fsync`ed (file + parent dir), and atomically replaced via `dir_fd` (never using `/tmp` or following symlinks).
   - **Pre-commit, Pre-push & CI repo-hygiene guard (`dash-roadmap check-repo`):**
     - **Explicit local hook install (`git config core.hooksPath .githooks`):** installs both `.githooks/pre-commit` (`--staged`) and `.githooks/pre-push` (`--pre-push`, inspecting all outgoing commit trees/blobs not yet on remote, since `pre-commit` sees only staged content) so leaks are caught BEFORE leaving local disk.
     - Scans paths and file content for:
       1. Any tracked/staged/outgoing symlink (git mode `120000` rejected).
       2. Forbidden paths/globs (`state/`, `transcripts/`, `summaries/`, `history/`, `backups/`, `local.yml`, `*.local.yml`, `roadmap-state.json`, `drive-cursor.json`, `drift-report.json`, `*.vtt`, `*.srt`, `*.bak`, `*.sqlite*`, `.env*`).
       3. Private binding patterns in content: non-placeholder `drive_folder_id`/`folder_id`, Slack private/public channel or user IDs matching `\b[CGU](?=[A-Z0-9]*[0-9])[A-Z0-9]{8,}\b` (covers `G`-prefixed private channels while excluding pure-alpha GitHub enums like `COLLABORATOR`), email addresses outside `LICENSE`/standard attribution, and tokens. **No blanket `tests/` exemption:** only explicitly allowlisted synthetic fixture paths (enumerated in `repo_guard.py`) may contain synthetic Slack ID shapes.
     - **CI workflow** runs `dash-roadmap check-repo --tracked` as a second-line safety net alongside `pytest` and `ruff`.
3. **Clean Separation of Repos:**
   - `dashpay/roadmap` (PUBLIC): CLI tools, configs, bot skills, tests, docs.
   - `dashpay/platform` + Org Project #3 (`Platform team`, `/orgs/dashpay/projects/3`) (PUBLIC): canonical Milestones, Roadmap Epic issues, PRs, and board. Zero managerial scripts added to `dashpay/platform`.
   - `dashpay/stale_prs_are_bad` (PUBLIC): stays strictly read-only PR Hygiene; consumed via `https://pr-hygiene.services.dash.org/api/v1/*`. Layer C adds a minimal read-only `priority` label field (coordinated with sibling track `dashboard`).
   - `dashpay/platform-issues`: left untouched.

---

## 2. Repository & Runtime Directory Layout

### Repository (`dashpay/roadmap` — public, git-tracked)

```text
dashpay/roadmap/
  .githooks/
    pre-commit                    # Runs `dash-roadmap check-repo --staged` before commits leave local disk
  docs/
    SPEC.md                       # This specification
    DASHPM_SETUP.md               # DashPM bot setup, staged rollout, isolation boundary
  teams/
    platform/
      config.yml                  # Public team config (GitHub org/project, per-repo branches/milestones, status map)
      releases.yml                # Active release, Milestones, Release Gates, canonical Epics (5.2–8.0), PR overrides
  src/dash_roadmap/
    __init__.py
    config.py                     # Multi-team YAML loader + strict schema validation
    state_guard.py                # Team-root confinement, no-follow atomic I/O, anti-git-tree guard
    repo_guard.py                 # Staged & tracked repo hygiene check (symlinks, state files, private bindings)
    github_client.py              # Paginated GitHub GraphQL/REST client (aborts on incomplete reads)
    pr_hygiene.py                 # Read-only HTTP client for pr-hygiene.services.dash.org/api/v1/*
    bootstrap.py                  # Idempotent Project V2 cleanup + fields/milestones/epics (dry-run default)
    sync.py                       # Deterministic roadmap-state.json builder + safe Project summary sync
    digest.py                     # Deterministic Slack/Markdown formatter (escaped, budget-reserved <3900 chars)
    local_config.py               # Layer B: private local.yml + env overrides (placeholder-rejecting)
    drive_transcripts.py          # Layer B: incremental Google Drive transcript fetch (`fetch-transcripts`)
    drift.py                      # Layer B: data-only LLM extractor + deterministic citation verifier (`drift`)
    cli.py                        # Unified CLI: `dash-roadmap {bootstrap,sync,digest,fetch-transcripts,drift,check-repo}`
  skills/
    dashpm/                       # DashPM Orca bot SOUL.md + roadmap-ops skill (Layer B)
  tests/                          # Unit, fixture, state-guard, pagination, dry-run, escaping tests
  .github/workflows/ci.yml        # uv pytest + ruff + check-repo --tracked
  pyproject.toml                  # Python >=3.12, managed with uv
```

### Runtime State (`$DASH_ROADMAP_STATE_DIR/teams/<team>/` — local disk, NEVER in git)

```text
~/.dash-roadmap/
  teams/
    platform/
      local.yml                   # Private bindings: slack_channel_id, drive_folder_id, roster overrides
      roadmap-state.json          # Latest deterministic sync snapshot (schema_version: 1)
      history/YYYY-MM-DD.json     # Optional daily snapshots for velocity deltas
      summaries/                  # Layer B: local extracted transcript summaries
      backups/                    # Local pre-mutation backups (e.g. Project V2 snapshot before apply)
      drive-cursor.json           # Layer B: incremental Google Drive file watermarks
      transcripts/                # Layer B: fetched transcript text (local only)
      drift-report.json           # Layer B: verified evidence-grounded drift analysis
```

---

## 3. Configuration Schemas (Multi-Team)

### 3.1 `teams/<team>/config.yml` (Public, git-tracked)

```yaml
schema_version: 1
team: platform
display_name: Dash Platform
github:
  org: dashpay
  project_number: 3
  primary_repo: dashpay/platform
  epic_label: roadmap-epic
  trusted_author_associations:
    - OWNER
    - MEMBER
    - COLLABORATOR
  repos:
    - name: dashpay/platform
      tracked_branches: ["v5.2-dev", "v5.3-dev", "v6.0-dev"]
      milestone_prefixes: ["v5.", "v6.", "v7.", "v8."]
    - name: dashpay/rust-dashcore
      tracked_branches: []
      milestone_prefixes: []
    - name: dashpay/tenderdash
      tracked_branches: []
      milestone_prefixes: []
    - name: dashpay/grovedb
      tracked_branches: []
      milestone_prefixes: []
    - name: dashpay/dash-evo-tool
      tracked_branches: []
      milestone_prefixes: []
pr_hygiene:
  base_url: https://pr-hygiene.services.dash.org
  dashboard_url: https://pr-hygiene.services.dash.org/
  max_snapshot_age_hours: 3
project_fields:
  release_gate: Release Gate
  health: Health
  pr_hygiene_summary: PR Hygiene Summary
  status: Status
  issue_type: Issue type
  issue_type_epic_option: Epic
  # Optional org-level GitHub Issue Type name (applied via issueTypeId if present on org)
  github_issue_type_name: null
status_mapping:
  done: ["Done"]
  in_review: ["In review / testing"]
  in_progress: ["In Progress"]
  todo: ["Todo"]
  ignored: ["Will Not Implement"]
```

### 3.2 `teams/<team>/releases.yml` (Public, git-tracked)

```yaml
schema_version: 1
team: platform
active_release: "5.2"
active_gates:
  - "5.2 Testing (Dec 15)"
  - "5.2 Release"
releases:
  - id: "5.2"
    milestone: v5.2.0
    protocol: 16                     # Optional (null/omitted for non-protocol teams like Mobile)
    theme: PQAI and real-time
    target_date: "2026-12-15"
    gates:
      - name: "5.2 Testing (Dec 15)"
        target_date: "2026-12-15"
        blocking: true
      - name: "5.2 Release"
        target_date: null
        blocking: true
      - name: "Core 25.0 (Jan)"
        target_date: "2027-01-31"
        blocking: false
      - name: "Core 25.1 (Feb)"
        target_date: "2027-02-28"
        blocking: false
  - id: "5.3"
    milestone: v5.3.0
    protocol: 17
    theme: Markets and randomness
    target_date: null
    gates:
      - name: "5.3 (PV17)"
        target_date: null
        blocking: true
  - id: "6.0"
    milestone: v6.0.0
    theme: Smart contracts (DashVM)
    target_date: "2027-06-30"
    gates:
      - name: "6.0 (DashVM)"
        target_date: "2027-06-30"
        blocking: true
  - id: "7.0"
    milestone: v7.0.0
    theme: Proof of Service
    target_date: null
    gates:
      - name: "7.0 Proof of Service"
        target_date: null
        blocking: false
  - id: "8.0"
    milestone: v8.0.0
    theme: State Sync
    target_date: null
    gates:
      - name: "8.0 State Sync"
        target_date: null
        blocking: false

epics:
  - key: "5.2/pq-identity-keys"
    title: "PQAI: Post-quantum identity keys (8 new key types)"
    release: "5.2"
    gate: "5.2 Testing (Dec 15)"
    initial_status: "Done"
    initial_health: "On Track"
    owners: ["QuantumExplorer"]
    summary: "ML-DSA-65/hashed/44, SLH-DSA-SHA2-128s, ML-KEM-768/1024, P-384, composite."
  # ... all 13 Platform 5.2 workstreams + 5.3 (randomness, token market) + 6.0 + 7.0 + 8.0

# Explicit PR-to-epic overrides keyed strictly by normalized `owner/repo#number`
pr_overrides:
  "dashpay/platform#6807": "5.2/pq-dashpay"
  "dashpay/platform#6809": "5.2/pq-dashpay"
  "dashpay/platform#5749": "5.3/native-randomness"
  "dashpay/platform#5529": "5.3/token-market"
  "dashpay/platform#4648": "8.0/state-sync"
  "dashpay/platform#5292": "8.0/state-sync"
```

### 3.3 `$DASH_ROADMAP_STATE_DIR/teams/<team>/local.yml` (Private, outside git)

```yaml
schema_version: 1
team: platform
slack:
  stage: 1                           # 1=Ivan private, 2=Ivan+Balazs+Sam, 3=#platform-internal
  channel_id: "C..."                 # Private Stage 1 channel ID (never in git)
  mention_leads: ["U..."]            # Optional Slack user IDs for escalations
drive:                               # Optional when calendar is set
  folder_id: "..."                   # Google Drive transcript folder ID (never in git)
  account_hint: "..."                # Optional Workspace email hint
calendar:                            # Optional when drive.folder_id is set
  calendar_id: "primary"             # Or a group calendar ID (never in git)
  title_patterns: ["..."]            # Case-insensitive substrings of event titles
  recurring_event_ids: []            # Exact recurringEventId allowlist; one filter list must be non-empty
  lookback_days: 30                  # 1..365
  docs_api: false                    # Read every Google Docs tab through the Docs API
```

---

## 4. Layer A — GitHub Project #3 Bootstrap & Deterministic Sync

### 4.1 Pagination & Complete-Read Invariant (Applies to BOTH `bootstrap` and `sync`)
- Every REST endpoint MUST follow `Link: rel="next"` pagination until exhausted.
- Every GraphQL connection — including nested connections (`items`, `fields`, `pullRequests`, `issues`, `closingIssuesReferences`, `subIssues`, `labels`, `assignees`) — MUST check `pageInfo { hasNextPage endCursor }` and paginate to completion.
- If ANY required collection cannot be completely read (truncation, HTTP error, GraphQL partial error), the command **aborts loudly** (for `bootstrap`, zero mutations executed; for `sync`, affected repo/feed is marked `unknown` and all dependent writes/recommendations are suppressed).

### 4.2 `dash-roadmap bootstrap --team platform [--apply] [--archive-plan <file>]`
- **Dry-run is the default.** Without `--apply`, executes zero GitHub mutations and prints a complete action plan (exact Project V2 item IDs + titles, field mutations, milestone actions, epic issues to create/attach). Also optionally writes an explicit JSON archive plan (`archive_item_ids[]` with `title` and `status` snapshot) into `$DASH_ROADMAP_STATE_DIR/teams/<team>/backups/` for review.
- **Safety & Idempotency guarantees:**
  1. **Reviewed Legacy Draft Archive (reversible, never delete):**
     - `--apply` NEVER blind-archives drafts by heuristic! Archiving only runs when `--archive-plan <reviewed_plan.json>` (confined inside `team_root`) is explicitly provided.
     - Immediately before calling `archiveProjectV2Item` for each listed `project_item_id`, re-fetches live Project V2 item state and verifies: (a) item exists and `isArchived == false`, (b) `content.__typename == "DraftIssue"`, and (c) `Status` is still empty/unset. Skips and warns if any item changed since review.
     - NEVER calls `deleteProjectV2Item`.
  2. **Project Field Type Validation & Safe Single-Select Updates:**
     - Checks existing Project V2 fields by case-insensitive name and validates exact GraphQL `__typename`:
       - `Release Gate`, `Health`, `Status` MUST be `ProjectV2SingleSelectField`; `PR Hygiene Summary` MUST be `ProjectV2Field` (`dataType == TEXT`).
       - `Issue type`: when `github_issue_type_name` is configured (native org Issue Types), accepts native `ProjectV2Field` (`dataType == ISSUE_TYPE`) and sets `issueTypeId` on the issue; only validates custom `ProjectV2SingleSelectField` when using the custom field branch (`github_issue_type_name: null`). Aborts loudly on type mismatch.
     - **Critical `updateProjectV2Field` option-ID safety:** Because GitHub's `updateProjectV2Field` REPLACES the entire `singleSelectOptions` array (omitting an existing option or recreating an option with a new ID clears existing item assignments even if the option name survives!), the updater MUST:
       1. Re-fetch the live field immediately before mutating, recording all existing `(id, name, color, description)`.
       2. Check live GraphQL schema support for `id` on `ProjectV2SingleSelectFieldOptionInput`: submit each existing option's `id` alongside its full metadata (`name`, `color`, `description`), appending only truly missing options. (If GitHub's schema refuses `id` on `updateProjectV2Field`, abort rather than silently regenerating option IDs and wiping item values — require adding missing options safely or creating only brand-new fields!)
       3. **Verify readback by option ID:** re-fetch the field immediately after mutation and confirm EVERY pre-existing option `id` (not just `name`) is still present; abort loudly if any existing ID changed or disappeared.
  3. **Milestones:**
     - Paginates `GET /repos/{primary_repo}/milestones?state=all&per_page=100` completely. Matches by exact title. Creates missing milestones (`v7.0.0`, `v8.0.0`); never modifies closed milestones or overwrites an existing `due_on` unless `--update-due-dates` is explicitly passed.
  4. **Canonical Epics (Cross-Run Serialized, Duplicate-Safe, Trust-Checked):**
     - Acquires an exclusive advisory lockfile (`$DASH_ROADMAP_STATE_DIR/teams/<team>/bootstrap.lock`, `fcntl.flock`) spanning the **entire lookup-through-create critical section** per project so concurrent runs cannot race and create duplicate epics.
     - Paginates ALL `primary_repo` issues (open + closed) and scans bodies for `<!-- dash-roadmap-epic: <team>/<epic_key> -->`.
     - **Untrusted marker rejection:** Ignores/warns on markers in issues whose `authorAssociation` is not in `config.github.trusted_author_associations` (`OWNER`, `MEMBER`, `COLLABORATOR`), preventing external users from hijacking an epic key.
     - **Duplicate marker rejection:** If `> 1` trusted issue carries the same marker, aborts loudly naming both issue numbers.
     - **Serialized creation:** Creates missing issues sequentially (one at a time) with label `epic_label` (created if missing), milestone, assignees, and body containing the marker + summary. Sets `issueTypeId` via GraphQL when `config.project_fields.github_issue_type_name` is configured and resolved on the org; otherwise sets custom Project V2 `Issue type` single-select option (`Epic`).
     - **Respect deliberate human clears:** Sets initial `Status`, `Health`, `Release Gate`, and Project `Issue type` **ONLY on items newly attached by this bootstrap run** (or newly created issues), NEVER re-populating empty fields on items that were already on the Project board (a human may have deliberately cleared a field).

### 4.3 `dash-roadmap sync --team platform [--sync-project] [--apply]`
- **Read-only on GitHub by default** (writes only `$DASH_ROADMAP_STATE_DIR/teams/<team>/roadmap-state.json` via atomic no-follow `dir_fd` write).
- **Canonical PR Identity:** Every PR is keyed by normalized `(owner.lower() + "/" + repo.lower(), pr_number)` (e.g. `dashpay/platform#6807`). Bare `#<n>` references in PR bodies resolve **strictly within that PR's own repository**; cross-repo references MUST be explicit `owner/repo#<n>`.
- **Freshness, Max-Age, Missing & Mixed-Snapshot Semantics:**
  - Reads PR Hygiene `GET /api/v1/repos`, `/api/v1/prs`, `/api/v1/people` (15s timeout, zero auth).
  - Enforces `config.pr_hygiene.max_snapshot_age_hours` (default `3` hours) against `generated_at` across **ALL three endpoints** (`/repos`, `/prs`, `/people`) AND per-repo `data_as_of`, **even when `stale == false`**, and verifies all three endpoints agree on the same snapshot `generated_at` (detecting mid-ingest mixed snapshots).
  - If PR Hygiene is unavailable, exceeds `max_snapshot_age_hours` on any endpoint/repo, marks a repo `stale: true`, lacks an open PR observed on GitHub (`missing_from_pr_hygiene`), or serves mixed-timestamp snapshots across endpoints/repos:
    - Affected PRs get `hygiene_status: "unknown"` (NEVER `"clean"`).
    - Affected epics get `hygiene_complete: false`.
    - Deterministic recommendations depending on unknown hygiene state are **suppressed** (replaced by a staleness/unavailable warning).
    - `--sync-project --apply` **skips writing** `PR Hygiene Summary` for any epic with `hygiene_complete == false`, preventing degraded data from overwriting valid Project V2 summaries.
- **Deterministic PR → Epic Linking (ordered precedence):**
  1. Explicit PR body trailer: `(?im)^Roadmap:\s*([a-z0-9._/-]+)\s*$` matching a configured `epic.key` (supports multiple trailers).
  2. GitHub issue linkage: PR `closingIssuesReferences` (fully paginated) or explicit `Closes/Fixes/Part of/Refs #<n>` (local repo) / `owner/repo#<n>` matching a verified Roadmap Epic issue or one of its paginated GitHub Sub-issues.
  3. Explicit `pr_overrides` in `releases.yml` (matched by normalized `owner/repo#number`).
  4. **No silent heuristic guessing:** Remaining open PRs in a repo targeting one of that repo's `tracked_branches` or matching its `milestone_prefixes` (or an active release milestone) are emitted explicitly in `unmapped_prs[]`.
- **`roadmap-state.json` Contract (`schema_version: 1`):**
  - Top-level keys: `schema_version`, `team`, `active_release`, `active_gates[]`, `generated_at`, `project_url`, `pr_hygiene` (`available`, `generated_at`, `endpoint_timestamps`, `stale_repos[]`, `expired_repos[]`, `mixed_snapshots`, `error`), `releases[]`, `gates[]`, `epics[]`, `owners[]`, `unmapped_prs[]`, `recommended_actions[]`.
  - Status classification uses `config.status_mapping` (`done`, `in_review`, `in_progress`, `todo`, `ignored`) — zero hardcoded status names.
  - Per-gate metrics (`gates[]`): `name`, `release`, `target_date`, `days_to_gate` (int or null), `blocking`, `epics_total`, `epics_done`, `epics_in_review`, `epics_in_progress`, `epics_todo`, `completion_pct`, `open_prs_by_stage`, `late_prs_count`, `hygiene_complete`.
  - Per-epic metrics (`epics[]`): `key`, `issue_number`, `issue_url`, `project_item_id`, `title`, `release`, `gate`, `status`, `health`, `derived_health` (`Unknown` when `hygiene_complete == false`), `hygiene_complete`, `owners[]`, `linked_prs[]` (each with `key`, `repo`, `number`, `title`, `url`, `author`, `draft`, `hygiene_status`, `stage`, `engine_state`, `lateness`, `asks[]`, `objectors[]`, `blockers[]`, `next_action`, `since`), `pr_hygiene_summary` (≤160 chars), `blocked_reasons[]`.
  - Per-owner metrics (`owners[]`): `login`, `owned_epics[]`, `owed_reviews_count`, `active_prs`, `slot_limit`, `slot_capped`, `late_prs_count`, `unmapped_prs_authored[]`, `hygiene_available`.
  - Deterministic `recommended_actions[]`: ordered list of `{kind, priority, summary, epic_key, pr_keys[], actors[]}` (mergeable blocking PRs ready to land, late blocking PRs naming who holds the ball, slot-capped roadmap owners, open decisions / high unmapped PR counts) so standalone `dash-roadmap digest` needs zero live API calls.
- **Safe Project V2 Write-Back (`--sync-project --apply`):**
  - Updates ONLY the bot-owned `PR Hygiene Summary` text field on epics where `hygiene_complete == true` AND the value actually changed. Never overwrites human-edited `Status`, `Assignees`, `Release Gate`, or `Health`.

### 4.4 `dash-roadmap digest --team platform [--format slack|markdown|json]`
- Pure deterministic renderer over `roadmap-state.json` (+ optional verified `drift-report.json` in Layer B).
- **Strict Slack & Untrusted-Text Safety:**
  - Note: Slack `parse: "none"` disables auto-linking/mentions, **NOT** mrkdwn formatting (`*`, `_`, `~`, `` ` ``, `>` blockquotes).
  - Every untrusted string (PR titles, issue titles, logins, blocker strings, AND Layer B drift quotes/summaries) is sanitized into plain-text-safe form before insertion into Slack mrkdwn: strip ASCII control chars, collapse newlines to spaces, escape `&` → `&amp;`, `<` → `&lt;`, `>` → `&gt;`, and neutralize mrkdwn metacharacters (`*`, `_`, `~`, `` ` ``) + leading quote markers. (Where Slack Blocks are used, untrusted text uses `plain_text` objects.)
  - Links `<url|label>` are constructed strictly from validated canonical GitHub / PR Hygiene URLs.
  - **Budget reservation AFTER escaping:** The formatter computes the exact escaped byte/char length of:
    1. Header + freshness/staleness warning banner (top, never dropped),
    2. Footer with Project #3 Roadmap + PR Hygiene dashboard links (bottom, never dropped),
    and fits the middle sections cleanly inside the remaining budget so total escaped length is strictly `< 3900` chars without ever clipping warnings or links.
  - JSON payload always sets `parse: "none"`, `link_names: false`, `unfurl_links: false`, `unfurl_media: false`.

---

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
  - **Deterministic Citation Verifier (runs before rendering/posting):** Every finding (`on_plan | slipping | blocked | off_plan | scope_shift`) MUST contain a **non-empty** `citations[]` array of typed citations (`type: "snapshot"` or `type: "transcript"`), and EVERY citation MUST pass hard verification:
    - **Snapshot citations (`type: "snapshot"`):** `pr_key`, `stage`, and `age_hours` (computed deterministically as `floor((snapshot.generated_at - pr.since) / 3600)` when `pr.since` is present, else `null`) MUST match the current `roadmap-state.json` for the same `team`.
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
- **Phase 4 (Multi-Team Expansion):** Onboard **Dash Core** (`teams/core/`: `dashpay/dash`, Project #1 `Core Dev Backlog`, Core 25.0/25.1 PQAI gates) and **Mobile** (`teams/mobile/`: iOS/Android wallet repos) using the exact same `teams/<team>/` config, per-repo branch/milestone lists, `status_mapping`, and state schema with zero rewrite.
