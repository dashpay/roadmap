---
name: roadmap-ops
description: DashPM operational playbook for the dash-roadmap CLI. Use to refresh the roadmap snapshot, fetch meeting transcripts from Google Drive, verify drift findings, and render the Slack or Markdown digest for a team.
---

# Roadmap operations

All commands run from the `dashpay/roadmap` checkout with `uv run`, always with
`--team <team>` (currently `platform`). Runtime files live in
`$DASH_ROADMAP_STATE_DIR/teams/<team>/` and never enter Git. Communicate results
in English only.

## Daily flow

1. **Refresh the snapshot (read-only on GitHub):**
   `uv run dash-roadmap sync --team platform`
   Exit code `1` means some GitHub reads were incomplete; the digest will carry
   a warning. Do not add `--sync-project --apply` unless a lead confirms.
2. **Fetch new transcripts (needs `DASH_ROADMAP_GOOGLE_ACCESS_TOKEN`):**
   `uv run dash-roadmap fetch-transcripts --team platform --dry-run`, then the
   same command without `--dry-run`. Only new or changed files since the
   cursor are downloaded. Report counts, not transcript contents.
3. **Verify drift:**
   - With the isolated data-only LLM API configured
     (`DASH_ROADMAP_LLM_URL`, `DASH_ROADMAP_LLM_API_KEY`, `DASH_ROADMAP_LLM_MODEL`):
     `uv run dash-roadmap drift --team platform`
   - With a candidate report produced elsewhere (saved inside the team state
     directory): `uv run dash-roadmap drift --team platform --input-report candidate.json`
   Add `--dry-run` to check without writing `drift-report.json`. Rejected
   findings are listed with reasons; never re-add them by hand.
4. **Render the digest:**
   `uv run dash-roadmap digest --team platform --include-drift --format slack`
   Use `--format json` for a Slack-ready payload with link and mention parsing
   disabled. Post only to the channel configured for the current stage.

## Rules

- `drift` must run after `sync`: a report is bound to one snapshot
  (`snapshot_generated_at`). After a new sync, rerun `drift` or the digest will
  say the drift report is stale and omit it.
- Never paste transcript text, raw PR bodies, or `drift-report.json` contents
  into chat. Share the rendered digest only.
- Exit code `2` means a safety or configuration error (unsafe state path,
  placeholder IDs in `local.yml`, invalid team). Report it to a lead; do not
  work around it.
- `--apply` commands and posts to `#platform-internal` require explicit lead
  confirmation in the current conversation.
