# Xero Timesheet Assistant

A local application that rebuilds a monthly timesheet from evidence in **GitHub organization repositories** and **Google Calendar**. It proposes daily project allocations, lets you review, edit, and approve them, and then fills the **Xero Payroll Employee Portal** timesheet in a visible browser that you control.

> **It never submits, approves, or finalises a timesheet.** At most it types approved values into the form and, after you type a separate confirmation, clicks **Save draft**. You review and submit in Xero yourself.

## How it works

1. **Collect evidence.** Commits, pull requests, reviews, and issue activity by *your* GitHub user in the configured organizations, plus events from the calendars you select. Everything is stored in SQLite and keyed by source ID, so repeated collections never create duplicates.
2. **Classify.** Repositories and calendar keywords map to Xero tracking categories via `config/project_mapping.json`. Evidence that matches no project is `Unmapped`. Evidence that matches several projects is `ambiguous`. Both are left for you to review.
3. **Propose.** For each date the engine proposes minutes **only where it has a defensible basis**:
   - Scheduled calendar time that clearly belongs to one project. Overlapping events are counted once, and overlaps between different projects are left unallocated.
   - Optionally, the rest of the day when exactly one project has evidence that day and nothing is unclassified.
   - It never multiplies commit, pull request, or event counts, or lines of code, by any rate. When the duration is unknown the proposal stays *unknown* and you enter the time.
4. **Confirm and approve.** Proposed minutes and **confirmed** minutes are stored separately. Only confirmed minutes are validated and approved. A normal Monday-to-Friday day must total exactly **470 minutes (7 h 50 m)**. Weekends, leave, public holidays, and other exceptions must be documented. Approval stores a hash of the day, and any later change revokes it.
5. **Enter into Xero.** You log in manually (MFA supported). The app inspects the page, previews every change, asks for confirmation before overwriting anything, fills the approved cells, reads them back, checks row and daily totals, and only then lets you save a draft.

All internal arithmetic uses integer minutes. Minutes are converted to hours only for display and at the moment of entry into Xero (see [Hours format and rounding](#hours-format-and-rounding)).

## Project structure

```
app.py                        Streamlit entry point (multipage navigation)
config/
  project_mapping.json        Xero tracking categories ↔ repositories / calendar keywords
  xero_selectors.json         Selector profile for the Xero page (verify before filling)
core/
  settings.py                 Pydantic settings from .env + dashboard overrides, startup checks
  timeutils.py                Timezones, month bounds, Xero-style week segments, minute helpers
  hours.py                    Minutes ↔ Xero hour text (Decimal), rounding and balancing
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
  xero_browser.py             Playwright page object, planner, filler, verifier, worker thread
  xero_runs.py                Audit of Xero actions
  collection.py               Collection runs (recorded in collection_runs)
  context.py, projects.py     Wiring and project sync
ui/                           Dashboard pages (configuration, evidence, review, summary, Xero)
scripts/
  init_db.py                  Create/migrate the database
  xero_discover.py            Stand-alone, read-only discovery session
  xero-timesheet-collection.md  Prompt for a scheduled Claude task that drafts the month
                                without the app (read-only; never opens Xero)
tests/                        Unit, mocked-API, dashboard, and Playwright mock-page tests
  fixtures/mock_xero_timesheet.html
```

## Setup on macOS

### 1. Python environment

Python 3.12 or 3.13 is recommended (`brew install python@3.13` if needed).

```bash
cd ~/Devel/xero-timesheet-assistant
python3.13 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
python -m playwright install chromium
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

### 4. Xero timesheet URL and project mapping

Set `XERO_TIMESHEET_URL` in `.env` to the address of *your* timesheet in the Xero Employee Portal: open it in a normal browser and copy the URL. It must be an `https://…xero.com` address.

Then edit `config/project_mapping.json` (or use the **Configuration** page). Each project's `xero_name` must match the Xero tracking category exactly:

```json
{
  "projects": [
    {
      "xero_name": "Project - Example",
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
streamlit run app.py
```

Then open <http://localhost:8501>. `.streamlit/config.toml` binds the server to `localhost` only and disables usage statistics.

### 7. Run the tests

```bash
pytest
```

The tests need no GitHub, Google, or Xero credentials. The API tests use mocked HTTP and a fake Calendar API, and the browser tests use the local mock page `tests/fixtures/mock_xero_timesheet.html` in headless Chromium. No test ever opens Xero.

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
5. **Monthly summary:** totals by project and date, validated, pending, and exception day counts, unmapped evidence, and a clear *Ready for Xero* indicator.
6. **Xero automation:** follow steps 1–7 on the page (launch, log in, inspect, choose week, preview, fill, verify, optionally save draft). Repeat for each week shown by Xero. Then review and submit in Xero yourself.

## First safe Xero discovery session

The Xero page structure has **not** been verified by this code. `config/xero_selectors.json` holds generic, structure-based defaults and starts with `"verified_against_live_page": false`, and **filling is disabled until you change that**.

1. Run the stand-alone discovery script, which never types or clicks anything:

   ```bash
   python -m scripts.xero_discover
   ```

   Or use the dashboard: **Xero automation → Launch Xero browser**, then **Inspect page** and **Save discovery report**.
2. Log in to Xero yourself in the Chromium window (password and MFA are typed by you, never by the app), open the timesheet, and press Enter or click **Inspect page**.
3. Open `data/discovery/<timestamp>/report.json` and `screenshot.png`. These may contain personal data and are git-ignored. Check the report against the profile:

   | Check | Where in the report | Profile setting |
   |---|---|---|
   | The timesheet grid is a `<table>` (or `role=grid`) with date headers | `tables[]` | `grid_selector`, `header_cell_selector`, `body_row_selector`, `cell_selector` |
   | Date headers look like `Mon 2 Mar` or `02/03` | `tables[].headers` | `numeric_date_order` |
   | There is an *Earnings Rate* column, or `Timesheets` appears once for the whole sheet | `profile_check.earnings_rate_scope` | `earnings_rate_header_pattern`, `earnings_rate_label` |
   | The tracking or project column and its option names | `profile_check.tracking_options`, `inputs[].options` | `tracking_header_pattern` |
   | Hour inputs per day (one per cell) | `inputs[]` | `hour_input_selector` |
   | Row, daily, and weekly totals | `profile_check.rows[].row_total`, `daily_totals` | `total_header_pattern`, `footer_row_selector` |
   | Week-ending text and week navigation | `week_ending_text`, `profile_check.available_weeks` | `week_ending_pattern`, `week_navigation_selector` |
   | Exactly one **Save draft** button | `controls[]`, `profile_check.has_save_draft` | `save_draft_name_pattern` |
   | The decimal format Xero accepts (e.g. `7.83`) | type a value by hand in Xero and read it back | `.env` `XERO_HOURS_FORMAT`, `XERO_DECIMAL_PLACES` |

4. Adjust `config/xero_selectors.json` until `profile_check.issues` is empty and the rows, dates, and totals in the report match what you see. Then set `"verified_against_live_page": true` and note what you checked in `verified_notes`.
5. Do a first fill on a week with no existing values. **Verify**, compare the values with the screen, and discard or fix the values in Xero if anything looks wrong. **Save draft** only once you are satisfied.

If the grid uses custom (non-`<select>`) dropdowns, the app cannot create rows. It stops and asks you to add the `Timesheets` row for the project manually, then preview again.

## Safety controls

- **No submission path.** The code never targets Submit, Approve, Finalise, or Lodge. Every click goes through a guard that rejects those labels, and the guard can't be configured away.
- **Profile gate.** Filling is refused until the selector profile is marked as verified against the live page.
- **Preview first.** Every intended change is shown before anything is typed. Overwriting a non-empty value, or creating a row, needs a separate checkbox per change.
- **Stop on ambiguity.** Duplicate project rows, unknown dates, unreadable values, missing tracking categories, unapproved days, a page that changed since the preview, or existing values for projects outside the approved allocation all block the week.
- **Preserves other values.** Rows with other earnings rates (e.g. leave or overtime) and dates outside the selected month (in partial weeks) are never changed. They are flagged in the preview.
- **Read-back verification.** Each cell, each row total, and each daily total is compared with the approved plan. Save Draft needs a passing verification of the *same* plan hash, a fresh re-check immediately before clicking, and the typed phrase `SAVE DRAFT`.
- **URL check.** Browser actions run only on `https://payroll.xero.com/`.
- **No credentials stored.** No Xero password, cookies, or OAuth secrets go into SQLite. By default the browser context is ephemeral; set `XERO_PERSIST_BROWSER_PROFILE=true` only if you accept a local profile in `data/browser-profile/`.
- **Audit trail.** `audit_events`, `approval_records`, `collection_runs`, and `xero_entry_runs` record collections, proposals, edits (old and new values), approvals and revocations, every Xero preview, fill, verification, and draft save, and any Xero confirmation message.

## Hours format and rounding

470 minutes is 7.8333… hours, which is not exactly representable with two decimal places. The app therefore:

- Converts with exact `Decimal` arithmetic and ROUND_HALF_UP (`470 → 7.83`).
- Uses `XERO_ROUNDING_STRATEGY=balance_daily` by default. Entries are rounded so that they sum to the rounded daily total. For example, 235 + 235 minutes becomes `3.92 + 3.91 = 7.83` rather than `3.92 + 3.92 = 7.84`. Integer minutes are never changed, and every adjusted entry is flagged in validation and in the preview.
- With `per_entry`, entries are rounded independently, and any drift in the daily total becomes a validation error.
- Supports `XERO_HOURS_FORMAT=hhmm` (`7:50`) if discovery shows that Xero accepts it.

**Confirm during discovery** how many decimal places Xero accepts and how it displays them, and set `XERO_DECIMAL_PLACES` to match.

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
- Check that `github_repositories` holds `org/repo` names or bare repository names, not URLs (see [step 4](#4-xero-timesheet-url-and-project-mapping)).
- Keywords match whole words only, so `SAI` won't match "SAIL" or "Saibada".
- Saving the mapping on the **Configuration** page reclassifies existing evidence. If you edit the JSON file by hand instead, collect the evidence again. Either way, records you assigned by hand keep their assignment. Then regenerate proposals.

**Missing permissions**
- Calendar events you can only see as "busy" have no titles and stay `Unmapped`.
- Private repositories need the token's resource owner to be the organization.

**Browser and selectors**
- *"Executable doesn't exist"*: run `python -m playwright install chromium` inside the virtual environment.
- *"No timesheet grid with date column headers was found"*: you are not on the timesheet yet (or still on the login page), or the grid isn't a table. Check the discovery report and adjust `grid_selector` and the row/cell selectors.
- *"The browser is on … not the Xero timesheet"*: finish logging in and navigate to the timesheet, then inspect again.
- *"…changed since the preview"*: something on the page changed (including your own typing). Preview again.
- *Week navigation fails*: click the week in Xero yourself, then **Inspect page**.
- *Save draft not found*: check `save_draft_name_pattern` against `controls[]` in the report.

**Timezones**
- Dates are grouped in `APP_TIMEZONE` (default `Asia/Dili`, UTC+9). A commit at 23:30 UTC belongs to the *next* day in Dili.
- *"Unknown timezone"*: use an IANA name. The `tzdata` package is included for systems without a zone database.
- If days look shifted after changing the timezone, collect evidence again and regenerate proposals.

## Configuration reference

All variables are listed with comments in `.env.example`. Organizations, username, the issues toggle, calendars, and timezone can also be changed on the **Configuration** page. Those values are stored in the `app_settings` table, and secrets are rejected there. Settings that are passed explicitly (for example in tests) take precedence over dashboard values, which take precedence over `.env`.

## Known limitations

- The live Xero DOM, hours input format, rounding behaviour, week navigation, and draft-save confirmation text have **not** been verified. They are configurable and must be confirmed in the discovery session.
- Commits are read from each repository's default branch (GitHub's commit listing). Work that exists only on unmerged branches shows up through pull request activity, not individual commits.
- Row creation works only with native `<select>` controls. Otherwise add rows manually.
