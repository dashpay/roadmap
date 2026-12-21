---
name: roadmap-ops
description: DashPM operational playbook for the dash-roadmap CLI. Use to refresh the roadmap snapshot, fetch meeting transcripts from Google Drive, Google Calendar event attachments, or Drive search through Orca, verify drift findings, report counts, and post the digest to Slack for a team.
---

# Roadmap operations

All commands run from the `dashpay/roadmap` checkout with `uv run`, always with
`--team <team>` (currently `platform`). Runtime files live in
`$DASH_ROADMAP_STATE_DIR/teams/<team>/` and never enter Git. Communicate results
in English only.

You read only exit codes, fixed status codes, booleans, validated refs, and integer counts. Untrusted
text (titles, transcripts, quotes, drift prose) goes from the CLI straight to
Slack and never through you.

Pass `--bot-safe` to every `dash-roadmap` command. Stdout is then a single JSON object with
`"ok": true` plus counts, or `{"ok": false, "error_code": "<code>"}` on failure,
and stderr stays empty. Error codes: `unsafe_state_path`,
`local_config_invalid`, `config_invalid`, `drive_folder_mismatch`,
`source_mismatch`, `calendar_api_error`, `orca_drive_error`, `drive_too_large`, `drive_error`, `drift_stale_snapshot`, `drift_error`,
`slack_error`, `slack_invalid_post_ref`, `slack_main_queued_unverifiable`,
`slack_reply_failed`, `github_incomplete_read`, `stale_sync_write`, `state_file_missing`, `git_error`,
`io_error`, `invalid_data`, `bot_safe_unsupported`, `invalid_arguments`
(exit `2`), `unexpected_error` (exit `1`).

## Daily flow

1. **Refresh the snapshot (read-only on GitHub):**
   `uv run dash-roadmap sync --team platform --bot-safe`
   Exit codes:
   - `0`: complete. Continue.
   - `3`: partial. The snapshot was written, but GitHub reads were incomplete
     or PR Hygiene data was unavailable, stale, expired, mixed, or over
     the configured missing-PR threshold. Continue; the posted digest carries the warning.
   - `1`: failed. No new snapshot was written. **Stop. Do not post to Slack.**
     Report the `error_code` to a lead.
   - `2`: unsafe state path or configuration error. **Stop** and report.
2. **Fetch new transcripts (needs `DASH_ROADMAP_GOOGLE_ACCESS_TOKEN`, except
   for a `drive_search` source with `provider: orca`, which uses Orca's own
   Google sign-in):**
   `uv run dash-roadmap fetch-transcripts --team platform --bot-safe`
   Sources are the Drive folder, Google Docs attached to matching Calendar
   events, Drive search through `orca drive`, or any combination. Stdout holds
   only counts (`listed`, `fetched`, `skipped`, plus `calendar_events`,
   `calendar_docs` with a calendar source and `search_files` with a Drive
   search source). On `orca_drive_error`, report it; Google may not be
   connected in Orca for the configured account. On
   `drive_folder_mismatch` or `source_mismatch`, ask a lead before rerunning
   with `--reset-cursor`. On `calendar_api_error`, report it; the token may
   lack Calendar access.
3. **Verify drift (needs `DASH_ROADMAP_LLM_URL`, `DASH_ROADMAP_LLM_API_KEY`,
   `DASH_ROADMAP_LLM_MODEL` set to `gpt-6.2-sol`. The URL is HTTPS or a loopback HTTP proxy such as
   `http://127.0.0.1:8318/v1/chat/completions`):**
   `uv run dash-roadmap drift --team platform --bot-safe`
   Stdout holds `status` (`ok` or `rejected_findings`) and counts. Rejection
   reasons stay in `drift-report.json` for a human to review; do not open it.
4. **Deliver the roadmap digest and evidence thread:**
   `uv run dash-roadmap digest --team platform --include-drift --post-slack --bot-safe`
   The Slack app uses `DASH_ROADMAP_SLACK_BOT_TOKEN` and posts to the lead's
   `slack.channel_id` or `DASH_ROADMAP_SLACK_CHANNEL_ID`. Stage 3 requires explicit lead confirmation
   in the current conversation before this command. Stop before delivery if
   any earlier step exits `1` or `2`.
   If delivery is partial or uncertain, report the code and whether the main
   post was accepted or uncertain. A reply failure may leave the parent message visible.
   Never retry the main post on a partial or uncertain result.

## Rules

- Use only the documented `--bot-safe` commands. Never invoke `orca slack post`,
  `orca drive`, or `decide` directly. Never open state files, `outbox/`,
  `history/`, card, evidence, or preview artifacts, or read stderr.
- A drift report is bound to the transcript source (Drive folder and calendar
  filters) it was built from. After a source change, rerun `drift`; until then
  the digest omits drift with a warning.
- `drift` must run after `sync`: a report is bound to one snapshot. After a new
  sync, rerun `drift` or the digest will omit drift with a warning.
- Exit code `2` means a safety or configuration error (unsafe state path,
  placeholder IDs in `local.yml`, invalid team). Report the `error_code` to a
  lead; do not work around it.
- Never run `bootstrap`, `sync --sync-project`, or `--apply`; leads run those.
