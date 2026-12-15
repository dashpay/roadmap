# Dash Roadmap & Delivery Manager — Architecture & Data-Contract Spec

> **Status:** Block 0 Spec (pending `GPT-6.3 Astra` cross-model review)
> **Repository:** `dashpay/roadmap` (PUBLIC — code, release configs, skills, docs only)
> **MVP Scope:** `platform` team only (Layers A → B → C). Multi-team expansion (`core`, `mobile`) is **Phase 4**, supported structurally from Day 1 via the `team` dimension.

---

## 1. Core Principles & Boundaries

1. **Multi-Team Schema from Day 1 (`team` dimension):**
   - Every config file, CLI invocation (`--team <id>`), state path, and JSON schema is keyed by `team` (`teams/platform/...` now; `teams/core/...` and `teams/mobile/...` in Phase 4 with zero schema rewrite).
   - MVP implements **only** `teams/platform`. Do not add Core or Mobile data/scripts in Layers A–C.
2. **Strict Public-Repo Hygiene (Zero Runtime State, Transcripts, or Private IDs in Git):**
   - `dashpay/roadmap` is **PUBLIC**. It stores ONLY source code, public release configs, bot skills/prompts, tests, and documentation.
   - **Never committed to git:** `roadmap-state.json`, daily history snapshots, `drive-cursor.json`, transcripts, extracted transcript summaries, `drift-report.json`, private Slack channel IDs (e.g. Stage 1 test channel), Google Drive folder IDs, or credentials.
   - All runtime state and private bindings live outside any git repository under `$DASH_ROADMAP_STATE_DIR/teams/<team>/` (default: `~/.dash-roadmap/teams/<team>/`, inside the `DashPM` Orca bot home directory).
   - **Hard runtime guard (`state_guard.py`):** Every write path resolves symlinks (`Path.resolve()`) and walks all ancestor directories checking for `.git` (file or directory). If inside ANY git checkout, the CLI fails closed (`UnsafeStatePathError`, exit code 2).
   - **CI guard:** Fails if any tracked file matches forbidden state/transcript/secret patterns (`local.yml`, `roadmap-state.json`, `drive-cursor.json`, `drift-report.json`, `*.vtt`, `*.srt`, `transcripts/`, `state/`, `.env*`).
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
  docs/
    SPEC.md                       # This specification
  teams/
    platform/
      config.yml                  # Public team config (GitHub org/project/repos, PR Hygiene URL)
      releases.yml                # Milestones, Release Gates, canonical Epics (5.2–8.0), PR overrides
  src/dash_roadmap/
    __init__.py
    config.py                     # Multi-team YAML loader + strict schema validation
    state_guard.py                # Refuses reading/writing runtime state inside any git worktree
    github_client.py              # GitHub GraphQL/REST client (uses `gh` CLI or GITHUB_TOKEN)
    pr_hygiene.py                 # Read-only HTTP client for pr-hygiene.services.dash.org/api/v1/*
    bootstrap.py                  # Idempotent Project V2 cleanup + fields/milestones/epics (dry-run default)
    sync.py                       # Deterministic roadmap-state.json builder + safe Project summary sync
    digest.py                     # Deterministic Slack/Markdown digest formatter (escaped, <3900 chars)
    cli.py                        # Unified CLI: `dash-roadmap {bootstrap,sync,digest,check-repo}`
  skills/                         # DashPM Orca bot skills (Layer B)
  tests/                          # Unit, fixture, state-guard, dry-run, escaping tests
  .github/workflows/ci.yml        # uv pytest + ruff + repo-hygiene check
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
      drive-cursor.json           # Layer B: incremental Google Drive file watermarks
      transcripts/                # Layer B: fetched transcript text (local only)
      drift-report.json           # Layer B: evidence-grounded drift analysis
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
  repos:
    - dashpay/platform
    - dashpay/rust-dashcore
    - dashpay/tenderdash
    - dashpay/grovedb
    - dashpay/dash-evo-tool
  tracked_branches:
    - v5.2-dev
    - v5.3-dev
    - v6.0-dev
  epic_label: roadmap-epic
pr_hygiene:
  base_url: https://pr-hygiene.services.dash.org
  dashboard_url: https://pr-hygiene.services.dash.org/
project_fields:
  release_gate: Release Gate
  health: Health
  pr_hygiene_summary: PR Hygiene Summary
  status: Status
  issue_type: Issue type
```

### 3.2 `teams/<team>/releases.yml` (Public, git-tracked)

```yaml
schema_version: 1
team: platform
releases:
  - id: "5.2"
    milestone: v5.2.0
    protocol: 16
    theme: PQAI and real-time
    target_date: "2026-12-15"        # Testing gate target; milestone due_on optional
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
    protocol: null
    theme: Smart contracts (DashVM)
    target_date: "2027-06-30"
    gates:
      - name: "6.0 (DashVM)"
        target_date: "2027-06-30"
        blocking: true
  - id: "7.0"
    milestone: v7.0.0
    protocol: null
    theme: Proof of Service
    target_date: null
    gates:
      - name: "7.0 Proof of Service"
        target_date: null
        blocking: false
  - id: "8.0"
    milestone: v8.0.0
    protocol: null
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

# Explicit PR-to-epic overrides for already-open PRs that predate `Roadmap:` trailers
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
drive:
  folder_id: "..."                   # Google Drive transcript folder ID (never in git)
  account_hint: "..."                # Optional Workspace email hint
```

---

## 4. Layer A — GitHub Project #3 Bootstrap & Deterministic Sync

### 4.1 `dash-roadmap bootstrap --team platform [--apply]`
- **Dry-run is the default.** Without `--apply`, executes zero GitHub mutations and prints a complete action plan (exact item IDs, titles, fields, milestones, epics to create/attach).
- **Idempotency guarantees:**
  1. **Legacy Draft Archive (reversible, never delete):** Identifies Project V2 items where `content.type == "DraftIssue"` AND `status` is unset/empty AND not matched by any configured `epic.key`. Uses `archiveProjectV2Item` (reversible via GitHub UI Archived Items), NEVER `deleteProjectV2Item`.
  2. **Project Fields:** Checks existing fields by case-insensitive name. Creates missing fields (`Release Gate` SINGLE_SELECT, `Health` SINGLE_SELECT, `PR Hygiene Summary` TEXT). If a SINGLE_SELECT field exists with a subset of options, adds missing options without dropping existing option IDs (preserving existing item values!).
  3. **Milestones:** Checks `GET /repos/{primary_repo}/milestones?state=all` by exact title (`v5.2.0`, `v5.3.0`, `v6.0.0`, `v7.0.0`, `v8.0.0`). Creates missing milestones (`v7.0.0`, `v8.0.0`); never modifies closed milestones or overwrites an existing `due_on` unless `--update-due-dates` is passed.
  4. **Canonical Epics:** Searches existing `primary_repo` issues (open + closed) for the exact HTML marker `<!-- dash-roadmap-epic: <team>/<epic_key> -->`.
     - If missing: creates issue with label `roadmap-epic`, milestone, assignees, and body containing the marker + summary.
     - Attaches issue to Project V2 if not already present (idempotent `addProjectV2ItemById`).
     - Sets `Issue type = Epic`, `Release Gate`, `Status`, `Health` ONLY when the field is currently unset (or on newly created items), so human edits on Project #3 are never clobbered on re-runs!

### 4.2 `dash-roadmap sync --team platform [--sync-project] [--apply]`
- **Read-only by default** (writes only `$DASH_ROADMAP_STATE_DIR/teams/<team>/roadmap-state.json`).
- **Inputs:**
  1. `teams/<team>/config.yml` + `teams/<team>/releases.yml`
  2. GitHub GraphQL: Project V2 items (fields, linked issues/PRs, milestones, assignees), open PRs across `config.github.repos` (number, title, author, baseRefName, milestone, isDraft, body, `closingIssuesReferences`, updatedAt), and epic sub-issues if any.
  3. Live PR Hygiene Public API (`GET /api/v1/repos`, `/api/v1/prs`, `/api/v1/people` — read-only, 15s timeout, zero auth).
- **Freshness & Fail-Visible Handling:**
  - Records `pr_hygiene.available` (`true`/`false`), `pr_hygiene.generated_at`, `pr_hygiene.stale_repos[]`, and `pr_hygiene.error` (if unreachable).
  - Never reports PRs as "clean" or "zero blockers" when PR Hygiene is unreachable or stale; surfaces an explicit staleness warning in `roadmap-state.json` and the Slack digest.
- **Deterministic PR → Epic Linking (ordered precedence):**
  1. Explicit PR body trailer: `(?im)^Roadmap:\s*([a-z0-9._/-]+)\s*$` matching a configured `epic.key` (supports multiple trailers if a PR spans epics).
  2. GitHub linkage: PR `closingIssuesReferences` or explicit `#<issue_number>` (`Closes/Fixes/Part of/Refs #<n>`) matching a Roadmap Epic issue or one of its GitHub Sub-issues.
  3. Explicit `pr_overrides` in `releases.yml` (matched by `owner/repo#number`).
  4. **No silent heuristic guessing:** Remaining open PRs targeting any `config.github.tracked_branches` (e.g. `v5.2-dev`, `v5.3-dev`) or carrying an active release milestone are emitted explicitly in `unmapped_prs[]`.
- **`roadmap-state.json` Contract (`schema_version: 1`):**
  - Top-level keys: `schema_version`, `team`, `generated_at`, `project_url`, `pr_hygiene`, `releases[]`, `gates[]`, `epics[]`, `owners[]`, `unmapped_prs[]`, `recommended_actions[]`.
  - Per-gate metrics: `name`, `release`, `target_date`, `days_to_gate` (int or null), `blocking`, `epics_total`, `epics_done`, `epics_in_review`, `epics_in_progress`, `epics_todo`, `completion_pct`, `open_prs_by_stage`, `late_prs_count`.
  - Per-epic metrics: `key`, `issue_number`, `issue_url`, `project_item_id`, `title`, `release`, `gate`, `status`, `health`, `derived_health`, `owners[]`, `linked_prs[]` (enriched with PR Hygiene `stage`, `engine_state`, `draft`, `lateness`, `asks`, `objectors`, `blockers`, `next_action`, `since`), `pr_hygiene_summary` (≤160 chars), `blocked_reasons[]`.
  - Per-owner metrics: `login`, `owned_epics[]`, `owed_reviews_count`, `active_prs`, `slot_limit`, `slot_capped`, `late_prs_count`, `unmapped_prs_authored[]`.
  - Deterministic `recommended_actions[]`: ordered top unblocking actions (1. mergeable blocking PRs ready to land; 2. late blocking PRs naming who holds the ball; 3. slot-capped roadmap owners; 4. open decisions / high unmapped PR count on active release branch).
- **Safe Project V2 Write-Back (`--sync-project --apply`):**
  - Updates ONLY the bot-owned `PR Hygiene Summary` text field when the new string differs from the current value. Never overwrites human-edited `Status`, `Assignees`, `Release Gate`, or `Health`.

### 4.3 `dash-roadmap digest --team platform [--format slack|markdown|json]`
- Pure deterministic renderer over `roadmap-state.json` (+ optional `drift-report.json` in Layer B).
- **Security & Slack Safety (matching `stale_prs_are_bad/service/src/slack.rs`):**
  - Escapes `&` → `&amp;`, `<` → `&lt;`, `>` → `&gt;`, strips ASCII control chars and collapses newlines in all untrusted GitHub strings (PR titles, issue titles, logins, blocker text).
  - Constructs Slack `<url|label>` links strictly from validated canonical GitHub/PR Hygiene URLs — never from user-supplied text.
  - Enforces hard `< 3900` character limit with clean line-boundary truncation + link to Project #3 Roadmap view.
  - JSON payload always sets `parse: "none"`, `link_names: false`, `unfurl_links: false`, `unfurl_media: false`.
- **Digest Structure:**
  1. **Release Pulse:** Active release (`Platform 5.2 · PV16`), current gate + days remaining, epic progress (`X/Y done`), blocking PRs by stage. (Stale PR Hygiene warning line if applicable.)
  2. **Critical Path & Blockers:** Non-done blocking epics with live PR Hygiene stages, age, and exact reviewer/author holding the ball.
  3. **Drift & Unmapped Activity:** Count + top unmapped PRs on active release branches (e.g. `v5.2-dev`), slot-capped owners, and (Layer B) transcript drift highlights.
  4. **Recommended Moves Today:** Top 3 concrete deterministic actions + links to Project #3 Roadmap & PR Hygiene dashboard.

---

## 5. Layer B — Direct Google Drive Transcripts, Drift Analyzer & `DashPM` Orca Bot

- **Dedicated Orca Bot (`DashPM`, `bot:848bd23c-d83e-4241-a5d7-2b02670638e7`):** Isolated `SOUL.md`, `MEMORY.md`, skills, and automations (`hostMcpServers: false`, zero inherited MCP tools). Keeps `bot:Dasha` strictly Ivan's personal assistant.
- **Strictly English-Only Policy:** `DashPM` MUST communicate **only in English** across all surfaces (Slack, GitHub, Orca chats) — never Russian.
- **Honest Security & Isolation Boundary (OS/Runtime vs. Prompt Layer):**
  - *What Orca enforces at the runtime layer (Phase 1):*
    1. Dedicated bot folder workspace (no other repos attached) and `hostMcpServers: false` (no inherited host MCP tools).
    2. Separate Slack connector and Orca's **"Who can ask"** sender allowlist (Stage 1: Ivan only; Stage 2: Ivan + Balazs + Sam only — trusted team leads, never public/external users).
  - *What is NOT OS-isolated in Phase 1 (honest limitation):*
    - An Orca `antigravity` bot on Shumadesk still executes its local file/shell tools under Ivan's macOS UID (`ivanshumkov`). Therefore, `SOUL.md` restrictions forbidding reads of `~/`, other repos, other bots, or CLIProxy are **prompt-layer controls**, NOT kernel/OS containment against adversarial prompt injection (e.g. crafted PR titles, issue comments, or transcripts).
  - *Mitigations in Phase 1 & Hard Containment Path:*
    1. **Code-level containment:** `dash-roadmap` CLI performs all GitHub/PR Hygiene/Drive fetching & Slack escaping deterministically; `state_guard.py` refuses writes inside any git tree; untrusted PR/issue/transcript text is wrapped in inert data tags; zero automatic GitHub/Slack mutations from untrusted text.
    2. **Hard `SOUL.md` lockdown:** Explicitly forbids reading/writing outside `DashPM`'s managed folder + `$DASH_ROADMAP_STATE_DIR`, forbids contacting other bots or reading `~/.claude` / `~/Projects` / `CLIProxy`, and limits shell invocations strictly to `dash-roadmap` CLI commands.
    3. **Before Stage 3 (whole team) — true OS isolation:** Either expose `dash-roadmap` via a narrow containerized/non-root MCP server (if keeping Orca longer) OR graduate to **Phase 2 hosted AWS container** (`uid 65532`, zero access to Ivan's Mac, scoped GitHub App token, strict Slack user-ID RBAC).
- **Direct Google Drive Fetch (`drive-transcripts`):**
  - Reads `drive.folder_id` from `$DASH_ROADMAP_STATE_DIR/teams/<team>/local.yml`.
  - Fetches files modified since `drive-cursor.json` watermark (`modifiedTime` + file ID set for tie-breaking), exporting Google Docs as `text/plain` and downloading `.vtt` / `.txt` / `.md` directly into `$DASH_ROADMAP_STATE_DIR/teams/<team>/transcripts/` (never in git).
- **Evidence-Grounded Drift Analyzer (`roadmap-drift`):**
  - Compares extracted transcript commitments/scope changes against `roadmap-state.json`.
  - Produces `$DASH_ROADMAP_STATE_DIR/teams/<team>/drift-report.json` (`schema_version: 1`):
    - Each finding (`classification`: `on_plan | slipping | blocked | off_plan | scope_shift`) MUST pass schema validation requiring non-empty `citations[]` (`pr_key` + `stage` + `age`, and/or `meeting_date` + `speaker` + `verbatim_quote`). Any ungrounded finding is rejected by the validator!
  - **Prompt-injection containment:** Untrusted transcript text and PR titles are wrapped in inert data tags; `DashPM` never executes GitHub mutations directly from transcript text — it proposes board updates for human confirmation.
- **Staged Rollout:** Stage 1 (Ivan private Slack channel) → Stage 2 (+ Balazs & Sam) → Stage 3 (`#platform-internal` at `08:05 UTC` or Mon/Wed/Fri).

---

## 6. Layer C — PR Hygiene Priority Integration (`dashpay/stale_prs_are_bad`)

- Coordinated with sibling track `dashboard` (`orca_session_id:a612353e-7fb0-4ade-a7d8-0a8d2835c1dd`) before opening PR.
- Strictly read-only, zero new external API calls: `src/fetcher.rs` already fetches PR `labels`.
- Parses optional `priority` (`critical | high | medium | low`) from standard labels (`priority: critical`, `priority: high`, `priority: medium`, `priority: low`) — highest priority wins if multiple exist; `null` if absent.
- Propagates optional `priority` through `dashboard.json` (backward-compatible), `pr-hygiene-service` API (`?priority=critical` optional filter), dashboard UI badge/filter, and compact `[critical]` marker in Slack digests so release-blocking 5.2 PRs stand out immediately.

---

## 7. Future Phases (Out of 2–3 Day MVP Scope)

- **Phase 2 (Hosted Team Bot):** Migrate `DashPM` from Orca bot to a hosted container (`dashpay/infra` AWS, Slack Socket Mode, scoped GitHub App, Slack user-ID RBAC, interactive Approve/Dismiss mutation buttons, dedicated LLM API). Reuses 100% of `dashpay/roadmap` CLI, schemas, and skills.
- **Phase 4 (Multi-Team Expansion):** Onboard **Dash Core** (`teams/core/`: `dashpay/dash`, Project #1 `Core Dev Backlog`, Core 25.0/25.1 PQAI gates) and **Mobile** (`teams/mobile/`: iOS/Android wallet repos) using the exact same `teams/<team>/` config and state schema with zero rewrite.
