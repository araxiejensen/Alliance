# Alliance-Informed Matching

Flask implementation of an alliance-informed matching workflow that:

- Collects a transient client screener per intake (raw answers are not persisted).
- Collects and persists clinician screener responses in `ClinicianProfiles`.
- Scores and ranks top clinician matches per intake using hard filters + weighted fit components.
- Stores operational `MatchRecords` in a staff-facing **New Client Matches** workflow.
- Supports triage routing, rerun during active transient session, assignment finalization, manual override, and optional notifications.

## Data Model

### `ClinicianProfiles` (persistent)
Stores clinician/intern screener fields including role, licensure states, modalities, risk competence, style sliders, orientation/spirituality stance, experience tags, and acceptance status.

### `MatchRecords` (persistent; New Client Matches)
Stores only minimal client metadata, ranked matches with rationales, assignment status, notification status, and staff notes.

No raw client screener payload is written to persistent storage.

## Matching Model Summary

1. Safety routing gate (immediate danger / self-harm with plan -> triage by default).
2. Hard filters (accepting, state, format, modality, language, payment, availability, risk competence requirements).
3. Scores:
   - ClinicalFit (concern + acuity + risk competence)
   - AllianceFit (style sliders + orientation + spirituality)
   - HiddenMismatchFit (Q27-Q29)
   - IdentityFit (only when client marks identity importance)
4. Weighted total + tie-breakers.
5. Ranked top `TOP_N_MATCHES` (default 3) with rationale.

## Run Locally

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Then open [http://127.0.0.1:5001](http://127.0.0.1:5001).

## Vercel Deployment

This repo is configured for Vercel with:

- `api/index.py` (WSGI entrypoint)
- `vercel.json` (route all paths to Flask app)

### Required Vercel Environment Variables

- `DATABASE_URL` (recommended: Vercel Postgres)
- `FLASK_SECRET_KEY`
- `CRON_SECRET` (required for `/api/cron/*` endpoints)
- `TOP_N_MATCHES` (optional, default `3`)
- `TRANSIENT_TTL_HOURS` (optional, default `2`)
- SMTP variables if email delivery is desired:
  - `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS`, `SMTP_FROM`
  - `TRIAGE_STAFF_EMAIL`
  - `DEFAULT_CLINICIAN_EMAIL`
  - `DEFAULT_CLIENT_EMAIL`

### Notes for Vercel

- Staff password, editable question sets, and transient screener rerun data are now DB-backed (not local files/in-memory), so they work in serverless.
- If `DATABASE_URL` is not provided on Vercel, the app falls back to `/tmp` SQLite storage, which is ephemeral and not suitable for production persistence.
- Default initial staff password is `Gardening`; change it immediately from the staff UI after first login.

## Staff Modules Added

- `Locations`: add/rename/activate/deactivate clinic locations.
- `Offices`: set office count per location, rename offices, toggle active, and set room type.
- `Room Scheduler`: create scheduled events and assign rooms with overlap conflict checks using room buffer minutes from settings.
- `Email Outbox`: create drafts, select multiple drafts, open via `mailto`, mark sent, or cancel.
- `Scheduler Wizard`: lock monthly preferences, dry-run scheduler, publish in-office blocks, queue schedule emails.
- `Scheduling Guardrails Settings`: prime-time windows, operating hours, preference deadlines, fairness lookback, PTO policy values.
- `PTO Approvals`: review/approve/deny clinician PTO requests with ledger-backed balances.

## Clinician Portal Added

- `/clinician/preferences` monthly hard constraints + soft preferences submission.
- `/clinician/pto` PTO balance + request submission + history.
- `/clinician/schedule` read-only monthly schedule view.

## Vercel Cron Jobs

Configured in `vercel.json`:

- `/api/cron/monthly-scheduler` (monthly publish run)
- `/api/cron/pto-accrual` (daily PTO accrual; starts after waiting period)

Both routes require a valid `CRON_SECRET` (Bearer token or `secret` query parameter), use GET, and implement lock + idempotency safeguards.

## Email Notifications

Set SMTP env vars to send emails:

- `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS`, `SMTP_FROM`
- `TRIAGE_STAFF_EMAIL`
- `DEFAULT_CLINICIAN_EMAIL`
- `DEFAULT_CLIENT_EMAIL`

If SMTP is not configured, email content is logged to `notifications.log` and match record notification status is still updated.

## Notes

- `TOP_N_MATCHES` controls ranked output size.
- `TRANSIENT_TTL_HOURS` controls how long rerun can reuse transient client screener responses.
- This system provides recommendations; it does not claim clinical certainty.
