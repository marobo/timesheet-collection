"""Standalone, read-only Xero discovery session.

Opens a visible browser at the timesheet URL. You log in yourself (including
MFA) and navigate to the timesheet. When you press Enter, the script records
the page *structure* (headings, tables, inputs, buttons; no hidden fields,
passwords, or cookies) plus a screenshot, and checks the current selector
profile against it. It never types into the page or clicks anything.

Usage:  python -m scripts.xero_discover
"""

from __future__ import annotations

import json
from datetime import datetime

from playwright.sync_api import sync_playwright

from core.settings import Settings
from services.xero_browser import SelectorProfile, XeroTimesheetPage


def main() -> None:
    settings = Settings()
    profile = SelectorProfile.load(settings.xero_selectors_file)
    target = settings.discovery_output_dir / datetime.now().strftime("%Y%m%d-%H%M%S")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=False)
        page = browser.new_context().new_page()
        page.goto(settings.xero_timesheet_url)
        input("\nLog in to Xero in the browser window (including MFA), open the timesheet, then press Enter here… ")
        if not page.url.startswith("https://payroll.xero.com/"):
            print(f"The browser is on {page.url.split('?')[0]}, not payroll.xero.com. Nothing recorded.")
            browser.close()
            return
        target.mkdir(parents=True, exist_ok=True)
        report = XeroTimesheetPage(page, profile).discovery_report()
        page.screenshot(path=str(target / "screenshot.png"), full_page=True)
        (target / "report.json").write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        check = report["profile_check"]
        print(f"\nSaved discovery report to {target}")
        print(f"Week ending: {check['week_ending']}  dates: {check['dates']}")
        print(f"Rows found: {len(check['rows'])}  tracking options: {check['tracking_options']}")
        print(f"Save draft found: {check['has_save_draft']}  Submit detected (never clicked): {check['has_submit']}")
        for issue in check["issues"]:
            print(f"  ISSUE: {issue}")
        for warning in check["warnings"]:
            print(f"  warning: {warning}")
        input("\nPress Enter to close the browser… ")
        browser.close()


if __name__ == "__main__":
    main()
