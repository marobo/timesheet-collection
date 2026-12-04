# Timesheet Assistant

A Streamlit application (run locally or on Streamlit Community Cloud) that rebuilds a monthly timesheet from evidence in **GitHub organization repositories** and **Google Calendar**. It proposes daily project allocations and lets you review, edit, and approve them. You then enter the approved hours into your payroll timesheet yourself.

## How it works

1. **Collect evidence.** Commits, pull requests, reviews, and issue activity by *your* GitHub user in the configured organizations, plus events from the calendars you select. Everything is stored in SQLite and keyed by source ID, so repeated collections never create duplicates.
2. **Classify.** Repositories and calendar keywords map to projects (payroll tracking categories) via `config/project_mapping.json`. Evidence that matches no project is `Unmapped`. Evidence that matches several projects is `ambiguous`. Both are left for you to review.
3. **Propose.** For each date the engine proposes minutes **only where it has a defensible basis**:
   - Scheduled calendar time that clearly belongs to one project. Overlapping events are counted once, and overlaps between different projects are left unallocated.
   - Optionally, the rest of the day when exactly one project has evidence that day and nothing is unclassified.
   - It never multiplies commit, pull request, or event counts, or lines of code, by any rate. When the duration is unknown the proposal stays *unknown* and you enter the time.
4. **Confirm and approve.** Proposed minutes and **confirmed** minutes are stored separately. Only confirmed minutes are validated and approved. A normal Monday-to-Friday day must total exactly **470 minutes (7 h 50 m)**. Weekends, leave, public holidays, and other exceptions must be documented. Approval stores a hash of the day, and any later change revokes it.

All internal arithmetic uses integer minutes. Minutes are converted to hours only for display and for the hours format (see [Hours format and rounding](#hours-format-and-rounding)).

## Project structure

```
app.py                        Streamlit entry point (multipage navigation)
config/
  project_mapping.json        Projects (tracking categories) ↔ repositories / calendar keywords
core/
  settings.py                 Pydantic settings from .env + dashboard overrides, startup checks
  timeutils.py                Timezones, month bounds, week segments, minute helpers
  hours.py                    Minutes ↔ hour text (Decimal), rounding and balancing
  mapping.py                  Mapping schema, conservative classifier (Unmapped / ambiguous)
  redaction.py                Token redaction for logs and messages
collectors/
  github.py                   GitHub REST: pagination, rate limits, permissions, timezone
  google_calendar.py          Google Calendar API (OAuth, read-only scopes)
models/
  database.py                 SQLite schema, versioned migrations, audit log
  schemas.py                  Pydantic models for evidence and exceptions
services/
  evidence.py                 Ingestion, de-duplication, overlap detection
  allocation.py               Proposal engine, confirmations, approvals, exceptions
  validation.py               Daily/monthly validation and summary
  collection.py               Collection runs (recorded in collection_runs)
  context.py, projects.py     Wiring and project sync
ui/                           Dashboard pages (configuration, evidence, review, summary)
scripts/
  init_db.py                  Create/migrate the database
  xero-timesheet-collection.md  Prompt for a scheduled Claude task that drafts the month
                                without the app (read-only; never opens Xero)
tests/                        Unit, mocked-API, and dashboard tests
```

## Setup on macOS

### 1. Python environment

Python 3.12 or 3.13 is recommended (`brew install python@3.13` if needed).

```bash
cd ~/Devel/timesheet-collection
python3.13 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements-dev.txt   # runtime + test dependencies
cp .env.example .env
```

### 2. GitHub read-only access

Create a **fine-grained personal access token** at <https://github.com/settings/personal-access-tokens/new>:

- **Resource owner:** the organization. Repeat for each organization, or use a classic token if your organizations do not allow fine-grained tokens.
- **Repository access:** All repositories (or the ones you work on).
- **Permissions (all read-only):** *Contents*, *Metadata*, *Pull requests*, *Issues*.
- The organization may need to approve the token (**Settings → Personal access tokens** in the organization).

Then set the following in `.env`:

```
GITHUB_TOKEN=github_pat_...
GITHUB_ORGANIZATIONS=your-org,another-org
GITHUB_USERNAME=your-login        # optional cross-check
```

Activity is always filtered by the login that owns the token (`GET /user`), not by display names. The token stays in `.env`: it is never written to the database, shown in the dashboard, or logged.

### 3. Google Calendar OAuth (manual, one time)

1. Open <https://console.cloud.google.com/> and create or select a project.
2. **APIs & Services → Library → Google Calendar API → Enable**.
3. **APIs & Services → OAuth consent screen**: choose *External* (or *Internal* for Workspace), fill in the app name and your email, and add yourself as a **test user**.
4. Under **Data access / Scopes**, add `.../auth/calendar.calendarlist.readonly` and `.../auth/calendar.events.readonly`. These are the only scopes requested.
5. **Credentials → Create credentials → OAuth client ID → Application type: Desktop app**, then download the JSON.
6. Save the file as `secrets/google_oauth_client.json`, then restrict access to it:

   ```bash
   mkdir -p secrets && chmod 700 secrets
   mv ~/Downloads/client_secret_*.json secrets/google_oauth_client.json
   chmod 600 secrets/google_oauth_client.json
   ```

7. Make sure `.env` has `GOOGLE_OAUTH_CLIENT_FILE=secrets/google_oauth_client.json`.
8. In the dashboard, go to **Configuration → Authorise Google Calendar** and complete the consent screen in your browser. The token is written to `secrets/google_token.json` with mode `0600`. Then click **Load calendar list** and choose the calendars to collect.

`secrets/` and `data/` are git-ignored.

### 4. Project mapping

Edit `config/project_mapping.json` (or use the **Configuration** page). Each project's `name` is the project name shown in the dashboard; use the exact tracking-category name from your payroll timesheet:

```json
{
  "projects": [
    {
      "name": "Project - Example",
      "github_repositories": ["my-org/example-api", "my-org/example-*"],
      "calendar_keywords": ["Example", "EX"],
      "aliases": [],
      "active": true
    }
  ]
}
```

- **Repositories** are matched as `org/repo` (when the pattern contains `/`) or as the bare repository name, case-insensitively, with `*` and `?` wildcards. **Do not use URLs.** A pattern like `https://github.com/my-org/example-api` matches nothing, so that repository's activity stays `Unmapped`.
- **Calendar keywords and aliases** are matched case-insensitively as whole words: `MIS` matches "PAS MIS sync" but not "Mission". A match in the event title gives medium confidence. A match only in the description gives low confidence.
- A repository may belong to only one project. A keyword that several projects share makes the matching events `ambiguous`.
- `Unmapped` is reserved and can't be used as a project name.

### 5. Initialise SQLite

```bash
python -m scripts.init_db
```

This creates `data/timesheet.db`, applies migrations, syncs projects from `config/project_mapping.json`, and prints any configuration problems. The dashboard also does this automatically on start.

### 6. Start the dashboard

```bash
streamlit run app.py --server.address localhost
```

Then open <http://localhost:8501>. `--server.address localhost` keeps the dashboard reachable from this machine only. (`.streamlit/config.toml` doesn't set the address, so the same file works on Streamlit Community Cloud.) Usage statistics are disabled.

### 7. Run the tests

```bash
pip install -r requirements-dev.txt   # if you installed only requirements.txt
pytest
```

The tests need no GitHub or Google credentials. The API tests use mocked HTTP and a fake Calendar API.

## Deploying to Streamlit Community Cloud

The hosted app works like the local one, with three differences: secrets come from the app's **Secrets** settings, Google Calendar can't run the browser consent flow, and the disk is temporary. Running on Community Cloud is detected automatically (the app lives under `/mount/src`). On another host, set `CLOUD_DEPLOYMENT=true`.

1. **Authorise Google Calendar locally first** (see [step 3](#3-google-calendar-oauth-manual-one-time)), so that `secrets/google_token.json` exists.
2. Push the repository to GitHub. `.env`, `secrets/`, and `data/` are git-ignored and are never uploaded.
3. On <https://share.streamlit.io>, choose **Create app**, select the repository and branch, and set the main file to `app.py`. Under **Advanced settings**, choose Python **3.13** (3.12 or later is required).
4. In **Advanced settings → Secrets**, paste the contents of [.streamlit/secrets.toml.example](.streamlit/secrets.toml.example) with your values:
   - `GITHUB_TOKEN`, `GITHUB_ORGANIZATIONS`, and optionally `GITHUB_USERNAME`.
   - `GOOGLE_TOKEN_JSON`: the full contents of your local `secrets/google_token.json`. The app writes it to temporary disk and refreshes the access token automatically. You don't need the OAuth client file in the cloud.
   - Any other variable from `.env.example` (for example `APP_TIMEZONE`) as a top-level key.
5. **Restrict access.** In the app's **Settings → Sharing**, select **Only specific people can view this app** and invite only yourself. The app shows your personal timesheet data and collects activity with your GitHub token, so don't make it public.
6. Deploy. Requirements come from `requirements.txt`. Test-only packages are in `requirements-dev.txt`.

**Data is temporary.** Community Cloud erases the disk whenever the app restarts, goes to sleep, or is redeployed. That erases the SQLite database (evidence, confirmations, approvals, and the audit trail) and any mapping changes made on the **Configuration** page.
- At the end of each session, use **Configuration → Data backup → Download database backup**. When you return, use **Restore from a backup**. Evidence can always be collected again, but confirmations and approvals live only in the database.
- To keep mapping changes, use **Download project_mapping.json** and commit the file to `config/project_mapping.json`.

**Google token expiry.** If refreshing stops working (for example, the OAuth consent screen is still in *Testing*, so refresh tokens expire after 7 days, or you revoked access), authorise locally again and replace `GOOGLE_TOKEN_JSON`. Publishing the consent screen to *In production* avoids the 7-day expiry.

## Monthly workflow

1. **Sidebar:** pick the month.
2. **Configuration:** check organizations, calendars, timezone (`Asia/Dili`), and project mappings. Use **Test GitHub connection**.
3. **Evidence:** run **Collect GitHub activity** and **Collect Calendar events**, then review `Unmapped` and ambiguous records. Assign a project or reject a record, and add repositories or keywords to the mapping so the next month is classified automatically.
4. **Daily review:** click **Generate / refresh proposals**. For each day:
   - Read the evidence summary, confidence, and notes, such as overlaps, unclassified time, or remaining minutes that can't be split defensibly.
   - Use **Accept proposed minutes as confirmed**, or type minutes into **Confirmed (min)**.
   - Add projects that left no evidence (**Add a project manually**), with a note.
   - Mark leave, public holidays, reduced days, travel, fieldwork, or approved weekend work under **Leave, holidays, and exceptions**. A description is required, and so are explicit expected minutes for anything other than leave or holidays.
   - Click **Approve this day**. Approval is blocked while there are validation errors.
5. **Monthly summary:** totals by project and date, validated, pending, and exception day counts, unmapped evidence, and a clear *Ready for timesheet entry* indicator, plus a CSV download.
6. **Enter the hours** into your payroll timesheet yourself, using the monthly summary.

## Audit trail

`audit_events`, `approval_records`, and `collection_runs` record collections, proposals, edits (old and new values), approvals, and revocations. No passwords, cookies, or OAuth secrets go into SQLite.

## Hours format and rounding

470 minutes is 7.8333… hours, which is not exactly representable with two decimal places. The app therefore:

- Converts with exact `Decimal` arithmetic and ROUND_HALF_UP (`470 → 7.83`).
- Uses `HOURS_ROUNDING_STRATEGY=balance_daily` by default. Entries are rounded so that they sum to the rounded daily total. For example, 235 + 235 minutes becomes `3.92 + 3.91 = 7.83` rather than `3.92 + 3.92 = 7.84`. Integer minutes are never changed, and every adjusted entry is flagged in validation.
- With `per_entry`, entries are rounded independently, and any drift in the daily total becomes a validation error.
- Supports `HOURS_FORMAT=hhmm` (`7:50`). Set `HOURS_DECIMAL_PLACES` to the number of decimal places your payroll system uses.

## Troubleshooting

**GitHub authentication**
- *401 / "GitHub rejected the token"*: the token has expired or was revoked. Create a new one and update `.env`.
- *Organization shows an error in Test connection*: the organization has not approved the fine-grained token, or requires SSO authorisation (for a classic token, use **Configure SSO → Authorize**).
- *"Skipped repository: Not found or not accessible"*: the token can't read that repository. This is reported and does not stop the collection.
- *GITHUB_USERNAME mismatch warning*: the token belongs to a different account. Activity is filtered by the token's user.

**GitHub rate limits**
- The search API allows about 30 requests a minute. The collector waits for resets of up to `GITHUB_MAX_RATE_LIMIT_WAIT_SECONDS` (default 90). Beyond that it stops with a partial run. Run it again later; existing records are updated, not duplicated.
- *"Search returned more than 1000 results"*: collect a shorter date range.

**Google OAuth**
- *"access_denied" / "app not verified"*: add your account as a test user on the consent screen.
- *redirect_uri_mismatch*: the OAuth client must be of the **Desktop app** type.
- *403 on a calendar*: the calendar isn't shared with you, or the Calendar API isn't enabled.
- *Token problems*: click **Forget local Google token** and authorise again. You can also revoke access at <https://myaccount.google.com/permissions>.

**Everything is `Unmapped`**
- Check that `github_repositories` holds `org/repo` names or bare repository names, not URLs (see [step 4](#4-project-mapping)).
- Keywords match whole words only, so `SAI` won't match "SAIL" or "Saibada".
- Saving the mapping on the **Configuration** page reclassifies existing evidence. If you edit the JSON file by hand instead, collect the evidence again. Either way, records you assigned by hand keep their assignment. Then regenerate proposals.

**Missing permissions**
- Calendar events you can only see as "busy" have no titles and stay `Unmapped`.
- Private repositories need the token's resource owner to be the organization.

**Timezones**
- Dates are grouped in `APP_TIMEZONE` (default `Asia/Dili`, UTC+9). A commit at 23:30 UTC belongs to the *next* day in Dili.
- *"Unknown timezone"*: use an IANA name. The `tzdata` package is included for systems without a zone database.
- If days look shifted after changing the timezone, collect evidence again and regenerate proposals.

## Configuration reference

### Upgrading from the Xero version

Older setups keep working without changes:

- Mapping files that still use the `xero_name` key are read as `name`. The file is rewritten with `name` the next time you save mappings on the **Configuration** page.
- The old environment variables `XERO_HOURS_FORMAT`, `XERO_DECIMAL_PLACES`, `XERO_ROUNDING_STRATEGY`, and `XERO_WEEK_END_WEEKDAY` are still accepted. The new names (`HOURS_FORMAT`, `HOURS_DECIMAL_PLACES`, `HOURS_ROUNDING_STRATEGY`, `WEEK_END_WEEKDAY`) win if both are set.
- On first start, database migration 2 renames `projects.xero_name` to `name`, drops the Xero-only columns and the `xero_entry_runs` table, and removes projects that were only ever seen on the Xero page and never used. Back up `data/timesheet.db` first if you want to keep the old Xero run history.


All variables are listed with comments in `.env.example`. Organizations, username, the issues toggle, calendars, and timezone can also be changed on the **Configuration** page. Those values are stored in the `app_settings` table, and secrets are rejected there. Settings that are passed explicitly (for example in tests) take precedence over dashboard values, which take precedence over `.env`.

## Known limitations

- Commits are read from each repository's default branch (GitHub's commit listing). Work that exists only on unmerged branches shows up through pull request activity, not individual commits.
