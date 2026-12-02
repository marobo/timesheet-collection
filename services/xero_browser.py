"""Visible-browser automation for the Xero Payroll Employee Portal timesheet.

Safety model
------------
* The user logs in manually (including MFA) in a visible browser. This code
  never sees, requests, or stores the Xero password, and never reads cookies.
* Nothing here can click Submit/Approve/Finalise: every click goes through
  :func:`assert_safe_to_click`, which rejects forbidden labels, and there is
  no code path that targets the Submit control (it is only *detected*).
* Selectors come from ``config/xero_selectors.json``. The defaults are
  generic and structure-based; filling is refused until the profile has been
  checked against a live discovery report and marked verified.
* Every fill is preceded by a preview plan. Overwriting a non-empty value or
  creating a row requires explicit per-change confirmation. Any ambiguity
  (duplicate rows, unknown dates, unreadable values, changed page) stops the
  workflow before anything is typed.
* After filling, values are read back and compared with the approved plan,
  including row and daily totals. Save Draft requires a passing verification
  of the same plan plus a typed confirmation phrase.
"""

from __future__ import annotations

import hashlib
import json
import logging
import queue
import re
import threading
from collections import Counter, defaultdict
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

from core.hours import HoursFormat, quantum

log = logging.getLogger(__name__)

SAVE_DRAFT_CONFIRMATION = "SAVE DRAFT"


class XeroAutomationError(Exception):
    """Base error; messages are written for the end user."""


class SubmissionBlockedError(XeroAutomationError):
    pass


class ProfileNotVerifiedError(XeroAutomationError):
    pass


class PlanBlockedError(XeroAutomationError):
    pass


class PageChangedError(XeroAutomationError):
    pass


class SelectorProfile(BaseModel):
    verified_against_live_page: bool = False
    verified_notes: str = ""
    grid_selector: str = "table"
    header_cell_selector: str = "thead tr > th, thead tr > td"
    body_row_selector: str = "tbody > tr"
    footer_row_selector: str = "tfoot > tr"
    cell_selector: str = ":scope > td, :scope > th"
    hour_input_selector: str = "input:not([type=hidden]):not([type=checkbox])"
    earnings_rate_header_pattern: str = r"earnings\s*rate"
    tracking_header_pattern: str = r"tracking|project|category"
    total_header_pattern: str = r"^\s*total\s*$"
    earnings_rate_label: str = "Timesheets"
    week_ending_pattern: str = r"week\s*ending"
    period_pattern: str = r"(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})\s*(?:-|–|—|to)\s*(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})"
    numeric_date_order: Literal["dmy", "mdy"] = "dmy"
    week_navigation_selector: str = "[role=tab], button, a"
    save_draft_name_pattern: str = r"^\s*save(\s+as)?\s+draft\s*$"
    submit_name_pattern: str = r"submit"
    add_row_name_pattern: str = r"^\s*\+?\s*add\s+(a\s+)?(new\s+)?row\s*$"
    draft_saved_pattern: str = r"draft\s+saved|saved\s+as\s+draft"
    forbidden_action_pattern: str = r"submit|approve|finali[sz]e|lodge|send|post\b|delete|remove"
    settle_timeout_ms: int = 1500

    @classmethod
    def load(cls, path: Path) -> SelectorProfile:
        return cls.model_validate(json.loads(path.read_text(encoding="utf-8")))


# Labels that must never be clicked, regardless of profile configuration.
_ALWAYS_FORBIDDEN = re.compile(r"submit|approve|finali[sz]e|lodge", re.IGNORECASE)


def assert_safe_to_click(label: str, profile: SelectorProfile) -> None:
    text = re.sub(r"\s+", " ", label or "").strip()
    if not text:
        raise SubmissionBlockedError("Refusing to click a control without a readable label.")
    if _ALWAYS_FORBIDDEN.search(text) or re.search(profile.forbidden_action_pattern, text, re.IGNORECASE):
        raise SubmissionBlockedError(f"Refusing to click '{text}': this control is not allowed to be automated.")


# --------------------------------------------------------------------------
# Date parsing
# --------------------------------------------------------------------------
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
_DMY_WORD = re.compile(r"(?<!\d)(\d{1,2})(?:st|nd|rd|th)?[\s\-]+([A-Za-z]{3,9})\.?(?:[\s\-,]+(\d{4})(?!\d))?")
_MDY_WORD = re.compile(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?!\d)(?:,?\s+(\d{4})(?!\d))?")
_NUMERIC = re.compile(r"(?<!\d)(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?(?!\d)")


def _month(name: str) -> int | None:
    return _MONTHS.get(name[:3].lower()) if name[:3].lower() in _MONTHS else None


def _infer_year(month: int, day: int, reference: date | None) -> date | None:
    if reference is None:
        return None
    candidates = []
    for year in (reference.year - 1, reference.year, reference.year + 1):
        try:
            candidates.append(date(year, month, day))
        except ValueError:
            continue
    return min(candidates, key=lambda d: abs((d - reference).days)) if candidates else None


def parse_display_date(text: str, reference: date | None = None, numeric_order: str = "dmy") -> date | None:
    """Parse the *first* date in text such as 'Mon 2 Mar', '02 Mar 2026', 'Mar 2, 2026', '2/3'.

    Returns None rather than guessing when the first date is incomplete.
    """
    if not text:
        return None
    clean = re.sub(r"\s+", " ", text).strip()
    for regex, kind in ((_DMY_WORD, "dmy"), (_MDY_WORD, "mdy")):
        for match in regex.finditer(clean):
            if kind == "dmy":
                day_s, mon_s, year_s = match.groups()
            else:
                mon_s, day_s, year_s = match.groups()
            month = _month(mon_s)
            if month is None:
                continue
            day = int(day_s)
            try:
                if year_s:
                    return date(int(year_s), month, day)
                return _infer_year(month, day, reference)
            except ValueError:
                return None
    match = _NUMERIC.search(clean)
    if match:
        a, b, year_s = match.groups()
        day, month = (int(a), int(b)) if numeric_order == "dmy" else (int(b), int(a))
        try:
            if year_s:
                year = int(year_s) + (2000 if len(year_s) == 2 else 0)
                return date(year, month, day)
            return _infer_year(month, day, reference)
        except ValueError:
            return None
    return None


# --------------------------------------------------------------------------
# Snapshot of the grid
# --------------------------------------------------------------------------
@dataclass
class GridCell:
    column_index: int
    work_date: date
    value: str | None
    editable: bool
    label: str | None = None


@dataclass
class GridRow:
    index: int
    earnings_rate: str | None
    tracking: str | None
    cells: dict[date, GridCell]
    row_total: str | None
    earnings_rate_is_select: bool = False
    tracking_is_select: bool = False


@dataclass
class GridSnapshot:
    url: str
    dates: list[date] = field(default_factory=list)
    week_ending: date | None = None
    week_ending_confirmed: bool = False
    period: tuple[date, date] | None = None
    rows: list[GridRow] = field(default_factory=list)
    daily_totals: dict[date, str] = field(default_factory=dict)
    weekly_total: str | None = None
    tracking_options: list[str] = field(default_factory=list)
    earnings_rate_options: list[str] = field(default_factory=list)
    earnings_rate_scope: Literal["row", "page", "unknown"] = "unknown"
    available_weeks: list[date] = field(default_factory=list)
    has_save_draft: bool = False
    has_submit: bool = False
    has_add_row: bool = False
    grid_index: int | None = None
    issues: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.issues

    def timesheet_rows(self, label: str) -> list[GridRow]:
        return [r for r in self.rows if norm(r.earnings_rate) == norm(label)]

    def to_dict(self) -> dict[str, Any]:
        return to_jsonable(asdict(self))


def to_jsonable(value: Any) -> Any:
    """Convert dataclass dumps (with date keys) into JSON-safe structures."""
    if isinstance(value, dict):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple | set):
        return [to_jsonable(v) for v in value]
    if isinstance(value, date | datetime | Decimal):
        return str(value)
    return value


def norm(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


_READ_GRIDS_JS = """
([gridSel, headerSel, rowSel, footerSel, cellSel, inputSel]) => {
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
  const readCells = tr => Array.from(tr.querySelectorAll(cellSel)).map(td => {
    const sel = td.querySelector('select');
    const inp = td.querySelector(inputSel);
    return {
      text: sel ? '' : norm(td.innerText || td.textContent),
      colspan: td.colSpan || 1,
      select: sel ? {
        selected: sel.selectedIndex >= 0 ? norm(sel.options[sel.selectedIndex].text) : '',
        options: Array.from(sel.options).map(o => norm(o.text)),
        disabled: sel.disabled
      } : null,
      input: inp ? {value: inp.value, disabled: inp.disabled, readOnly: inp.readOnly,
                    label: inp.getAttribute('aria-label') || inp.getAttribute('name') || null} : null
    };
  });
  return Array.from(document.querySelectorAll(gridSel)).map((g, gi) => ({
    index: gi,
    headers: Array.from(g.querySelectorAll(headerSel)).map(h => ({text: norm(h.innerText || h.textContent), colspan: h.colSpan || 1})),
    rows: Array.from(g.querySelectorAll(rowSel)).map(readCells),
    footers: Array.from(g.querySelectorAll(footerSel)).map(readCells)
  }));
}
"""

_NAV_TEXTS_JS = """
(sel) => Array.from(document.querySelectorAll(sel)).map((el, i) => ({
  index: i,
  text: (el.innerText || el.textContent || el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim(),
  selected: el.getAttribute('aria-selected') === 'true' || el.getAttribute('aria-current') !== null
}))
"""

_DISCOVERY_JS = """
(maxItems) => {
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim().slice(0, 200);
  const path = el => {
    const parts = [];
    for (let e = el; e && e.nodeType === 1 && parts.length < 6; e = e.parentElement) {
      if (e.id) { parts.unshift('#' + CSS.escape(e.id)); break; }
      const sibs = e.parentElement ? Array.from(e.parentElement.children).filter(c => c.tagName === e.tagName) : [];
      parts.unshift(e.tagName.toLowerCase() + (sibs.length > 1 ? `:nth-of-type(${sibs.indexOf(e) + 1})` : ''));
    }
    return parts.join(' > ');
  };
  const attrs = el => {
    const out = {};
    for (const a of el.attributes) {
      if (['id', 'name', 'role', 'type', 'placeholder', 'aria-label', 'aria-labelledby', 'title'].includes(a.name)
          || a.name.startsWith('data-')) out[a.name] = a.value.slice(0, 80);
    }
    if (el.classList.length) out['class'] = Array.from(el.classList).slice(0, 4).join(' ');
    return out;
  };
  const visible = el => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
  const q = s => Array.from(document.querySelectorAll(s)).filter(visible).slice(0, maxItems);
  const bodyText = document.body ? document.body.innerText : '';
  return {
    title: document.title,
    url: location.origin + location.pathname,
    headings: q('h1,h2,h3,h4,[role=heading]').map(el => norm(el.innerText)),
    tables: q('table,[role=grid],[role=table],[role=treegrid]').map(t => ({
      path: path(t), tag: t.tagName.toLowerCase(), attrs: attrs(t),
      headers: Array.from(t.querySelectorAll('th,[role=columnheader]')).slice(0, 40).map(h => norm(h.innerText)),
      rows: t.querySelectorAll('tr,[role=row]').length
    })),
    inputs: q('input:not([type=hidden]):not([type=password]),textarea,select,[contenteditable=true]').map(el => ({
      path: path(el), tag: el.tagName.toLowerCase(), attrs: attrs(el),
      value: el.tagName === 'SELECT' ? norm(el.options[el.selectedIndex] && el.options[el.selectedIndex].text)
             : (el.value || '').slice(0, 20),
      options: el.tagName === 'SELECT' ? Array.from(el.options).slice(0, 100).map(o => norm(o.text)) : undefined,
      disabled: !!el.disabled, readOnly: !!el.readOnly
    })),
    controls: q('button,[role=button],[role=tab],[role=link],a,input[type=submit],input[type=button]').map(el => ({
      path: path(el), tag: el.tagName.toLowerCase(), attrs: attrs(el),
      text: norm(el.innerText || el.value || el.getAttribute('aria-label')), disabled: !!el.disabled
    })),
    comboboxes: q('[role=combobox],[role=listbox],[aria-haspopup]').map(el => ({
      path: path(el), attrs: attrs(el), text: norm(el.innerText)
    })),
    week_ending_text: (bodyText.match(/week\\s*ending[^\\n]{0,40}/gi) || []).slice(0, 20),
    iframes: Array.from(document.querySelectorAll('iframe')).map(f => ({src: (f.src || '').split('?')[0].slice(0, 200), name: f.name}))
  };
}
"""


class XeroTimesheetPage:
    """Page object operating on an already-authenticated Playwright page."""

    def __init__(self, page: Any, profile: SelectorProfile) -> None:
        self.page = page
        self.profile = profile

    # -- reading ------------------------------------------------------------
    def discovery_report(self, max_items: int = 300) -> dict[str, Any]:
        """Structural summary of the page for selector verification.

        Hidden inputs (anti-forgery tokens) and password fields are excluded,
        and cookies/storage are never read.
        """
        report = self.page.evaluate(_DISCOVERY_JS, max_items)
        snapshot = self.inspect()
        report["profile_check"] = snapshot.to_dict()
        report["profile_verified_flag"] = self.profile.verified_against_live_page
        return report

    def _page_text(self) -> str:
        try:
            return self.page.inner_text("body")
        except Exception:  # noqa: BLE001
            return ""

    def _buttons(self, pattern: str) -> Any:
        return self.page.get_by_role("button", name=re.compile(pattern, re.IGNORECASE))

    def inspect(self, reference: date | None = None) -> GridSnapshot:
        p = self.profile
        snap = GridSnapshot(url=self.page.url)
        text = self._page_text()

        week_matches = list(re.finditer(p.week_ending_pattern, text, re.IGNORECASE))
        week_dates = []
        for i, match in enumerate(week_matches):
            stop = week_matches[i + 1].start() if i + 1 < len(week_matches) else len(text)
            segment = text[match.end(): min(stop, match.end() + 40)].split("\n")[0]
            parsed = parse_display_date(segment, reference, p.numeric_date_order)
            if parsed:
                week_dates.append(parsed)
        period_match = re.search(p.period_pattern, text, re.IGNORECASE)
        if period_match:
            start = parse_display_date(period_match.group(1), None, p.numeric_date_order)
            end = parse_display_date(period_match.group(2), None, p.numeric_date_order)
            if start and end:
                snap.period = (start, end)
        ref = reference or (week_dates[0] if week_dates else None) or (snap.period[1] if snap.period else None)
        if ref is None:
            ref = date.today()
            snap.warnings.append("No week-ending or period text found; years in date headers were inferred from today's date.")

        grids = self.page.evaluate(
            _READ_GRIDS_JS,
            [p.grid_selector, p.header_cell_selector, p.body_row_selector, p.footer_row_selector, p.cell_selector, p.hour_input_selector],
        )
        candidates = []
        for grid in grids:
            dated = [parse_display_date(h["text"], ref, p.numeric_date_order) for h in grid["headers"]]
            if sum(1 for d in dated if d) >= 1:
                candidates.append((grid, dated))
        if not candidates:
            snap.issues.append("No timesheet grid with date column headers was found. Check grid/header selectors against the discovery report.")
            return self._controls(snap, text)
        if len(candidates) > 1:
            snap.issues.append(f"{len(candidates)} grids with date headers were found; the timesheet grid is ambiguous.")
            return self._controls(snap, text)
        grid, dated = candidates[0]
        snap.grid_index = grid["index"]
        headers = [h["text"] for h in grid["headers"]]
        if any(h["colspan"] != 1 for h in grid["headers"]):
            snap.issues.append("Header cells span several columns; column alignment cannot be trusted.")
        date_cols = {i: d for i, d in enumerate(dated) if d}
        if len(set(date_cols.values())) != len(date_cols):
            snap.issues.append("The same date appears in more than one column.")
        snap.dates = sorted(date_cols.values())
        if snap.dates:
            span = (snap.dates[-1] - snap.dates[0]).days
            if span != len(snap.dates) - 1:
                snap.warnings.append("Date columns are not consecutive.")
            snap.week_ending = snap.dates[-1]
            snap.week_ending_confirmed = snap.week_ending in week_dates
            if week_dates and not snap.week_ending_confirmed:
                snap.warnings.append("The displayed 'week ending' text does not match the last date column.")
            elif not week_dates:
                snap.warnings.append("No 'week ending' text found; the week is identified from the date columns only.")

        def find_col(pattern: str) -> int | None:
            matches = [i for i, h in enumerate(headers) if i not in date_cols and re.search(pattern, h, re.IGNORECASE)]
            if len(matches) > 1:
                snap.issues.append(f"Several columns match /{pattern}/: {[headers[i] for i in matches]}")
            return matches[0] if len(matches) == 1 else None

        earn_col = find_col(p.earnings_rate_header_pattern)
        track_col = find_col(p.tracking_header_pattern)
        total_col = find_col(p.total_header_pattern)
        if track_col is None:
            snap.issues.append("No tracking category/project column was identified.")
        if earn_col is not None:
            snap.earnings_rate_scope = "row"
        elif re.search(r"(?<!\w)" + re.escape(p.earnings_rate_label) + r"(?!\w)", text):
            snap.earnings_rate_scope = "page"
            snap.warnings.append(f"No earnings-rate column; '{p.earnings_rate_label}' appears on the page and is assumed to apply to all rows.")
        else:
            snap.issues.append(f"Could not identify the '{p.earnings_rate_label}' earnings rate on this page.")

        def cell_value(cell: dict[str, Any]) -> str:
            return cell["select"]["selected"] if cell["select"] else cell["text"]

        tracking_opts: list[str] = []
        earnings_opts: list[str] = []
        for r_index, cells in enumerate(grid["rows"]):
            if len(cells) != len(headers):
                if any(c["input"] for c in cells):
                    snap.issues.append(f"Row {r_index + 1} has {len(cells)} cells but the header has {len(headers)}.")
                continue
            if any(c["colspan"] != 1 for c in cells):
                snap.issues.append(f"Row {r_index + 1} contains merged cells.")
                continue
            row = GridRow(
                index=r_index,
                earnings_rate=(norm(cell_value(cells[earn_col])) if earn_col is not None
                               else (p.earnings_rate_label if snap.earnings_rate_scope == "page" else None)),
                tracking=norm(cell_value(cells[track_col])) if track_col is not None else None,
                cells={},
                row_total=cells[total_col]["text"] if total_col is not None else None,
                earnings_rate_is_select=bool(earn_col is not None and cells[earn_col]["select"]),
                tracking_is_select=bool(track_col is not None and cells[track_col]["select"]),
            )
            if earn_col is not None and cells[earn_col]["select"]:
                earnings_opts += cells[earn_col]["select"]["options"]
            if track_col is not None and cells[track_col]["select"]:
                tracking_opts += cells[track_col]["select"]["options"]
            for c_index, work_date in date_cols.items():
                inp = cells[c_index]["input"]
                row.cells[work_date] = GridCell(
                    column_index=c_index,
                    work_date=work_date,
                    value=inp["value"] if inp else cells[c_index]["text"],
                    editable=bool(inp and not inp["disabled"] and not inp["readOnly"]),
                    label=inp["label"] if inp else None,
                )
            snap.rows.append(row)
        snap.tracking_options = sorted({o for o in tracking_opts if o})
        snap.earnings_rate_options = sorted({o for o in earnings_opts if o})

        for cells in grid["footers"]:
            if len(cells) != len(headers):
                continue
            for c_index, work_date in date_cols.items():
                snap.daily_totals[work_date] = cells[c_index]["text"]
            if total_col is not None:
                snap.weekly_total = cells[total_col]["text"]
            break

        nav = self.page.evaluate(_NAV_TEXTS_JS, p.week_navigation_selector)
        weeks = set()
        for item in nav:
            if re.search(p.week_ending_pattern, item["text"], re.IGNORECASE):
                parsed = parse_display_date(re.split(p.week_ending_pattern, item["text"], flags=re.IGNORECASE)[-1], ref, p.numeric_date_order)
                if parsed:
                    weeks.add(parsed)
        snap.available_weeks = sorted(weeks)
        return self._controls(snap, text)

    def _controls(self, snap: GridSnapshot, text: str) -> GridSnapshot:
        p = self.profile
        save = self._buttons(p.save_draft_name_pattern).count()
        snap.has_save_draft = save == 1
        if save == 0:
            snap.warnings.append("No 'Save draft' button found.")
        elif save > 1:
            snap.issues.append("More than one 'Save draft' button matched; the control is ambiguous.")
        snap.has_submit = self._buttons(p.submit_name_pattern).count() > 0
        snap.has_add_row = self._buttons(p.add_row_name_pattern).count() == 1
        return snap

    # -- navigation ---------------------------------------------------------
    def select_week(self, week_ending: date) -> GridSnapshot:
        current = self.inspect(week_ending)
        if current.week_ending == week_ending:
            return current
        p = self.profile
        nav = self.page.evaluate(_NAV_TEXTS_JS, p.week_navigation_selector)
        matches = []
        for item in nav:
            if not re.search(p.week_ending_pattern, item["text"], re.IGNORECASE):
                continue
            tail = re.split(p.week_ending_pattern, item["text"], flags=re.IGNORECASE)[-1]
            if parse_display_date(tail, week_ending, p.numeric_date_order) == week_ending:
                matches.append(item)
        if len(matches) != 1:
            raise XeroAutomationError(
                f"Could not find exactly one control for week ending {week_ending:%d %b %Y} (found {len(matches)}). "
                "Navigate to the week manually, then inspect again."
            )
        locator = self.page.locator(p.week_navigation_selector).nth(matches[0]["index"])
        assert_safe_to_click(matches[0]["text"], p)
        locator.click()
        self.page.wait_for_timeout(p.settle_timeout_ms)
        snap = self.inspect(week_ending)
        if snap.week_ending != week_ending:
            raise PageChangedError(f"After selecting the week, the grid shows {snap.week_ending} instead of {week_ending}.")
        return snap

    # -- editing ------------------------------------------------------------
    def _grid(self) -> Any:
        return self.page.locator(self.profile.grid_selector)

    def _cell(self, grid_index: int, row_index: int, column_index: int) -> Any:
        p = self.profile
        return (
            self._grid().nth(grid_index)
            .locator(p.body_row_selector).nth(row_index)
            .locator(p.cell_selector).nth(column_index)
        )

    def fill_cell(self, grid_index: int, row_index: int, column_index: int, text: str) -> str:
        target = self._cell(grid_index, row_index, column_index).locator(self.profile.hour_input_selector)
        if target.count() != 1:
            raise XeroAutomationError(f"Expected one input in row {row_index + 1}, column {column_index + 1}; found {target.count()}.")
        target.fill(text)
        target.press("Tab")
        return target.input_value()

    def add_row(self, grid_index: int, project: str, reference: date | None = None) -> int:
        """Add a row and choose the earnings rate and tracking category by exact text.

        Only native ``<select>`` controls are supported. Custom dropdowns stop
        the workflow so the user can add the row manually.
        """
        p = self.profile
        before = self.inspect(reference)
        button = self._buttons(p.add_row_name_pattern)
        if button.count() != 1:
            raise XeroAutomationError("Could not find exactly one 'Add row' control. Add the row manually in Xero.")
        assert_safe_to_click(button.inner_text() or "Add row", p)
        button.click()
        self.page.wait_for_timeout(min(p.settle_timeout_ms, 500))
        after = self.inspect(reference)
        if len(after.rows) != len(before.rows) + 1:
            raise PageChangedError("Clicking 'Add row' did not add exactly one row.")
        new_row = after.rows[-1]
        headers_js = self._grid().nth(grid_index).locator(p.header_cell_selector).all_inner_texts()
        headers = [norm(h) for h in headers_js]

        def col(pattern: str) -> int | None:
            hits = [i for i, h in enumerate(headers) if re.search(pattern, h, re.IGNORECASE)
                    and parse_display_date(h, after.week_ending) is None]
            return hits[0] if len(hits) == 1 else None

        for pattern, label, required in (
            (p.earnings_rate_header_pattern, p.earnings_rate_label, after.earnings_rate_scope == "row"),
            (p.tracking_header_pattern, project, True),
        ):
            if not required:
                continue
            c_index = col(pattern)
            if c_index is None:
                raise XeroAutomationError(f"Could not identify the column for '{label}' in the new row.")
            select = self._cell(grid_index, new_row.index, c_index).locator("select")
            if select.count() != 1:
                raise XeroAutomationError(
                    f"The new row does not use a standard dropdown for '{label}'. Add the row manually, then preview again."
                )
            options = [norm(o) for o in select.locator("option").all_inner_texts()]
            if options.count(label) != 1:
                raise XeroAutomationError(f"'{label}' is not exactly one of the available options.")
            select.select_option(label=label)
        check = self.inspect(reference)
        row = check.rows[new_row.index]
        if norm(row.tracking) != project or (check.earnings_rate_scope == "row" and norm(row.earnings_rate) != p.earnings_rate_label):
            raise PageChangedError(f"The new row shows '{row.earnings_rate}' / '{row.tracking}' instead of the requested values.")
        return new_row.index

    def save_draft(self, confirmation: str) -> dict[str, Any]:
        if confirmation != SAVE_DRAFT_CONFIRMATION:
            raise SubmissionBlockedError(f"Type exactly '{SAVE_DRAFT_CONFIRMATION}' to save a draft.")
        p = self.profile
        button = self._buttons(p.save_draft_name_pattern)
        if button.count() != 1:
            raise XeroAutomationError(f"Expected exactly one 'Save draft' button, found {button.count()}.")
        label = button.inner_text()
        if not re.search(p.save_draft_name_pattern, label, re.IGNORECASE):
            raise SubmissionBlockedError(f"Button label '{label}' does not look like Save Draft.")
        assert_safe_to_click(label, p)
        button.click()
        confirmation_text = None
        try:
            self.page.get_by_text(re.compile(p.draft_saved_pattern, re.IGNORECASE)).first.wait_for(timeout=10_000)
            confirmation_text = norm(self.page.get_by_text(re.compile(p.draft_saved_pattern, re.IGNORECASE)).first.inner_text())
        except Exception:  # noqa: BLE001 - absence of a message is reported, not fatal
            confirmation_text = None
        return {"clicked": label.strip(), "confirmation_text": confirmation_text}


# --------------------------------------------------------------------------
# Planning, applying, verifying
# --------------------------------------------------------------------------
ChangeAction = Literal["fill", "overwrite", "unchanged", "new_row"]


@dataclass
class PlannedChange:
    change_id: str
    work_date: date
    project: str
    action: ChangeAction
    row_index: int | None
    column_index: int | None
    current_text: str | None
    new_text: str
    minutes: int
    requires_confirmation: bool
    note: str = ""


@dataclass
class WeekPlan:
    week_ending: date | None
    grid_index: int | None
    changes: list[PlannedChange] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    expected_daily_totals: dict[date, str] = field(default_factory=dict)
    in_scope_dates: list[date] = field(default_factory=list)

    @property
    def plan_hash(self) -> str:
        payload = [(c.change_id, c.action, c.current_text, c.new_text) for c in self.changes]
        return hashlib.sha256(json.dumps([str(self.week_ending), payload]).encode()).hexdigest()[:16]

    @property
    def actionable(self) -> list[PlannedChange]:
        return [c for c in self.changes if c.action != "unchanged"]

    @property
    def confirmations_required(self) -> list[PlannedChange]:
        return [c for c in self.changes if c.requires_confirmation]

    def to_dict(self) -> dict[str, Any]:
        return to_jsonable(asdict(self) | {"plan_hash": self.plan_hash})


def _parse_or_blocker(hours: HoursFormat, text: str | None, where: str, blockers: list[str]) -> Decimal | None:
    try:
        return hours.parse(text)
    except ValueError:
        blockers.append(f"Unreadable value {text!r} at {where}.")
        return None


def plan_week(
    snapshot: GridSnapshot,
    entries: dict[date, dict[str, int]],
    problems: dict[date, str],
    month_dates: set[date],
    hours: HoursFormat,
    profile: SelectorProfile,
) -> WeekPlan:
    """Compare approved allocations with what Xero currently shows.

    Dates shown by Xero that fall outside the selected month are left alone.
    """
    plan = WeekPlan(week_ending=snapshot.week_ending, grid_index=snapshot.grid_index)
    plan.blockers += snapshot.issues
    plan.warnings += snapshot.warnings
    if not snapshot.dates:
        plan.blockers.append("No dates are visible in the Xero grid.")
        return plan
    plan.in_scope_dates = [d for d in snapshot.dates if d in month_dates]
    outside = [d for d in snapshot.dates if d not in month_dates]
    if outside:
        plan.warnings.append(f"{len(outside)} displayed date(s) are outside the selected month and will not be changed.")
    if not plan.in_scope_dates:
        plan.blockers.append("None of the displayed dates belong to the selected month.")
    for d in plan.in_scope_dates:
        if d in problems:
            plan.blockers.append(f"{d:%a %d %b}: {problems[d]} — approve it before entering into Xero.")

    label = profile.earnings_rate_label
    ts_rows = snapshot.timesheet_rows(label)
    by_tracking: dict[str, list[GridRow]] = defaultdict(list)
    for row in ts_rows:
        by_tracking[norm(row.tracking)].append(row)
    other_rows = [r for r in snapshot.rows if norm(r.earnings_rate) != norm(label)]

    for d in plan.in_scope_dates:
        for row in other_rows:
            cell = row.cells.get(d)
            if cell and cell.value and (not _safe_parse(hours, cell.value) or not hours.is_blank_or_zero(cell.value)):
                plan.warnings.append(
                    f"{d:%a %d %b}: row '{row.earnings_rate}' / '{row.tracking}' already has {cell.value}; it is preserved and "
                    "included in Xero's daily total."
                )

    for d in plan.in_scope_dates:
        if d not in entries:
            for row in ts_rows:
                cell = row.cells.get(d)
                if cell and cell.value and (not _safe_parse(hours, cell.value) or not hours.is_blank_or_zero(cell.value)):
                    plan.warnings.append(
                        f"{d:%a %d %b}: '{row.tracking}' already has {cell.value} but this date has no approved entries; it is left unchanged."
                    )
            continue
        day_entries = entries[d]
        formatted = hours.format_day(day_entries) if day_entries else {}
        total_minutes = sum(day_entries.values())
        plan.expected_daily_totals[d] = hours.daily_total_text(total_minutes) if total_minutes else "0"
        for project, value in formatted.items():
            change_id = f"{d.isoformat()}|{project}"
            rows = by_tracking.get(project, [])
            if len(rows) > 1:
                plan.blockers.append(f"'{project}' appears in {len(rows)} '{label}' rows; the target row is ambiguous.")
                continue
            if not rows:
                if snapshot.tracking_options and project not in snapshot.tracking_options:
                    plan.blockers.append(f"'{project}' is not an available tracking category in this Xero timesheet.")
                    continue
                if not snapshot.has_add_row:
                    plan.blockers.append(f"No '{label}' row for '{project}' and no Add row control was found. Add the row manually.")
                    continue
                plan.changes.append(PlannedChange(
                    change_id, d, project, "new_row", None, None, None, value.text, value.minutes, True,
                    f"Create a new '{label}' row for this project",
                ))
                continue
            row = rows[0]
            cell = row.cells.get(d)
            if cell is None:
                plan.blockers.append(f"No cell for {d:%a %d %b} in the '{project}' row.")
                continue
            if not _safe_parse(hours, cell.value):
                plan.blockers.append(f"Unreadable value {cell.value!r} for '{project}' on {d:%a %d %b}.")
                continue
            current = hours.parse(cell.value)
            if not cell.editable:
                plan.blockers.append(f"The {d:%a %d %b} cell for '{project}' is not editable.")
                continue
            if hours.values_equal(value.text, cell.value):
                action: ChangeAction = "unchanged"
            elif current is None or current == 0:
                action = "fill"
            else:
                action = "overwrite"
            note = ""
            if not value.exact:
                note = f"Rounded from {value.minutes} min"
            plan.changes.append(PlannedChange(
                change_id, d, project, action, row.index, cell.column_index, cell.value, value.text, value.minutes,
                action == "overwrite", note,
            ))
        for tracking, rows in by_tracking.items():
            if tracking in day_entries:
                continue
            for row in rows:
                cell = row.cells.get(d)
                if cell is None:
                    continue
                current = _parse_or_blocker(hours, cell.value, f"{tracking or '(no tracking)'} / {d}", plan.blockers)
                if current:
                    plan.blockers.append(
                        f"{d:%a %d %b}: '{tracking or '(no tracking category)'}' already has {cell.value} hours, which is not in the "
                        "approved allocation. Clear it manually in Xero or update the allocation."
                    )
    return plan


def _safe_parse(hours: HoursFormat, text: str | None) -> bool:
    try:
        hours.parse(text)
        return True
    except ValueError:
        return False


@dataclass
class ApplyResult:
    filled: list[str] = field(default_factory=list)
    created_rows: dict[str, int] = field(default_factory=dict)
    read_back: dict[str, str] = field(default_factory=dict)


def apply_plan(xpage: XeroTimesheetPage, plan: WeekPlan, confirmed: set[str]) -> ApplyResult:
    """Type approved values into the grid. Never saves or submits."""
    if not xpage.profile.verified_against_live_page:
        raise ProfileNotVerifiedError(
            "The selector profile has not been verified against the live Xero page. Run discovery, review "
            "config/xero_selectors.json, then set verified_against_live_page to true."
        )
    if plan.blockers:
        raise PlanBlockedError("The plan has blocking issues: " + " | ".join(plan.blockers))
    missing = [c.change_id for c in plan.confirmations_required if c.change_id not in confirmed]
    if missing:
        raise PlanBlockedError(f"{len(missing)} change(s) need explicit confirmation: {', '.join(missing)}")
    if plan.grid_index is None:
        raise PlanBlockedError("No grid identified.")

    current = xpage.inspect(plan.week_ending)
    if current.week_ending != plan.week_ending:
        raise PageChangedError("The displayed week changed since the preview. Preview again.")
    for change in plan.changes:
        if change.row_index is None:
            continue
        if change.row_index >= len(current.rows):
            raise PageChangedError("Rows changed since the preview. Preview again.")
        cell = current.rows[change.row_index].cells.get(change.work_date)
        if norm(current.rows[change.row_index].tracking) != change.project or cell is None or (cell.value or "") != (change.current_text or ""):
            raise PageChangedError(f"'{change.project}' on {change.work_date} changed since the preview. Preview again.")

    result = ApplyResult()
    for project in sorted({c.project for c in plan.changes if c.action == "new_row"}):
        result.created_rows[project] = xpage.add_row(plan.grid_index, project, plan.week_ending)
    after_rows = xpage.inspect(plan.week_ending)
    for change in plan.actionable:
        row_index = change.row_index if change.row_index is not None else result.created_rows[change.project]
        column_index = change.column_index
        if column_index is None:
            cell = after_rows.rows[row_index].cells.get(change.work_date)
            if cell is None:
                raise PageChangedError(f"No cell for {change.work_date} in the new '{change.project}' row.")
            column_index = cell.column_index
        result.read_back[change.change_id] = xpage.fill_cell(plan.grid_index, row_index, column_index, change.new_text)
        result.filled.append(change.change_id)
    return result


@dataclass
class VerificationResult:
    passed: bool
    plan_hash: str
    checked_cells: int = 0
    mismatches: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return to_jsonable(asdict(self))


def verify_plan(xpage: XeroTimesheetPage, plan: WeekPlan, hours: HoursFormat) -> VerificationResult:
    snap = xpage.inspect(plan.week_ending)
    result = VerificationResult(passed=False, plan_hash=plan.plan_hash)
    if snap.week_ending != plan.week_ending:
        result.mismatches.append(f"Grid shows week ending {snap.week_ending}, expected {plan.week_ending}.")
        return result
    label = xpage.profile.earnings_rate_label
    rows_by_project: dict[str, list[GridRow]] = defaultdict(list)
    for row in snap.timesheet_rows(label):
        rows_by_project[norm(row.tracking)].append(row)
    q = quantum(hours.decimal_places)

    def dec(text: str | None) -> Decimal:
        try:
            value = hours.parse(text) or Decimal(0)
        except ValueError:
            result.mismatches.append(f"Unreadable value {text!r}.")
            return Decimal(0)
        return value.quantize(q, rounding=ROUND_HALF_UP) if hours.mode == "decimal" else value

    for change in plan.changes:
        rows = rows_by_project.get(change.project, [])
        if len(rows) != 1:
            result.mismatches.append(f"Expected one '{change.project}' row, found {len(rows)}.")
            continue
        cell = rows[0].cells.get(change.work_date)
        result.checked_cells += 1
        if cell is None or not hours.values_equal(change.new_text, cell.value):
            result.mismatches.append(
                f"{change.work_date:%a %d %b} '{change.project}': expected {change.new_text}, Xero shows {cell.value if cell else 'nothing'}."
            )

    for project in {c.project for c in plan.changes}:
        for row in rows_by_project.get(project, []):
            if row.row_total is None or not row.row_total.strip():
                result.warnings.append(f"No row total shown for '{project}'.")
                continue
            computed = sum((dec(c.value) for c in row.cells.values()), Decimal(0))
            if computed != dec(row.row_total):
                result.mismatches.append(f"Row total for '{project}' is {row.row_total}; cells sum to {computed}.")

    for d in plan.in_scope_dates:
        all_rows_sum = sum((dec(r.cells[d].value) for r in snap.rows if d in r.cells), Decimal(0))
        shown = snap.daily_totals.get(d)
        if shown is not None and shown.strip():
            if dec(shown) != all_rows_sum:
                result.mismatches.append(f"Daily total for {d:%a %d %b} shows {shown}; rows sum to {all_rows_sum}.")
        elif d in plan.expected_daily_totals:
            result.warnings.append(f"No daily total shown for {d:%a %d %b}.")
        if d in plan.expected_daily_totals:
            ours = sum(
                (dec(r.cells[d].value) for r in snap.timesheet_rows(label) if d in r.cells), Decimal(0)
            )
            expected = dec(plan.expected_daily_totals[d])
            if ours != expected:
                result.mismatches.append(f"'{label}' rows on {d:%a %d %b} sum to {ours}; approved total is {expected}.")
    result.passed = not result.mismatches
    return result


# --------------------------------------------------------------------------
# Thread-confined browser for the Streamlit dashboard
# --------------------------------------------------------------------------
class BrowserWorker:
    """Owns a sync Playwright browser on one dedicated thread.

    Playwright's sync API is bound to the thread that started it, while
    Streamlit reruns scripts on different threads; all browser work is
    therefore marshalled onto this worker's thread.
    """

    def __init__(self, *, headless: bool = False, profile_dir: Path | None = None) -> None:
        self.headless = headless
        self.profile_dir = profile_dir
        self._queue: queue.Queue[tuple[Callable[[Any], Any], Future[Any]] | None] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._startup_error: BaseException | None = None

    @property
    def alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self, timeout: float = 60) -> None:
        if self.alive:
            return
        self._ready.clear()
        self._startup_error = None
        self._thread = threading.Thread(target=self._run, name="xero-browser", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout):
            raise XeroAutomationError("Browser did not start in time.")
        if self._startup_error:
            raise XeroAutomationError(f"Could not start the browser: {self._startup_error}. Run 'playwright install chromium'.")

    def _run(self) -> None:
        from playwright.sync_api import sync_playwright

        try:
            with sync_playwright() as pw:
                if self.profile_dir:
                    self.profile_dir.mkdir(parents=True, exist_ok=True)
                    context = pw.chromium.launch_persistent_context(str(self.profile_dir), headless=self.headless)
                    browser = None
                else:
                    browser = pw.chromium.launch(headless=self.headless)
                    context = browser.new_context()
                page = context.pages[0] if context.pages else context.new_page()
                self._ready.set()
                while True:
                    item = self._queue.get()
                    if item is None:
                        break
                    fn, future = item
                    try:
                        if page.is_closed():
                            page = context.new_page()
                        future.set_result(fn(page))
                    except BaseException as exc:  # noqa: BLE001 - forwarded to caller
                        future.set_exception(exc)
                context.close()
                if browser:
                    browser.close()
        except BaseException as exc:  # noqa: BLE001
            self._startup_error = exc
            self._ready.set()

    def call(self, fn: Callable[[Any], Any], timeout: float = 180) -> Any:
        if not self.alive:
            raise XeroAutomationError("The browser is not running. Click 'Launch Xero browser' first.")
        future: Future[Any] = Future()
        self._queue.put((fn, future))
        return future.result(timeout=timeout)

    def stop(self) -> None:
        if self.alive:
            self._queue.put(None)
            assert self._thread is not None
            self._thread.join(timeout=10)


@dataclass
class SessionState:
    snapshot: GridSnapshot | None = None
    plan: WeekPlan | None = None
    verification: VerificationResult | None = None
    last_fill_hash: str | None = None


class XeroAutomationController:
    """Dashboard-facing workflow with all safety gates applied."""

    def __init__(
        self,
        worker: BrowserWorker,
        profile: SelectorProfile,
        hours: HoursFormat,
        *,
        timesheet_url: str,
        allowed_url_prefix: str = "https://payroll.xero.com/",
    ) -> None:
        self.worker = worker
        self.profile = profile
        self.hours = hours
        self.timesheet_url = timesheet_url
        self.allowed_url_prefix = allowed_url_prefix
        self.state = SessionState()

    def _page_obj(self, page: Any) -> XeroTimesheetPage:
        return XeroTimesheetPage(page, self.profile)

    def _check_url(self, page: Any) -> None:
        if not page.url.startswith(self.allowed_url_prefix):
            raise XeroAutomationError(
                f"The browser is on {page.url.split('?')[0]}, not the Xero timesheet. Navigate back (log in if needed) and inspect again."
            )

    def launch(self) -> None:
        self.worker.start()
        self.worker.call(lambda page: page.goto(self.timesheet_url, wait_until="domcontentloaded"))

    def open_timesheet(self) -> str:
        return self.worker.call(lambda page: (page.goto(self.timesheet_url, wait_until="domcontentloaded"), page.url)[1])

    def current_url(self) -> str:
        return self.worker.call(lambda page: page.url.split("?")[0])

    def inspect(self, reference: date | None = None) -> GridSnapshot:
        def run(page: Any) -> GridSnapshot:
            self._check_url(page)
            return self._page_obj(page).inspect(reference)

        self.state = SessionState(snapshot=self.worker.call(run))
        return self.state.snapshot  # type: ignore[return-value]

    def discovery(self, output_dir: Path) -> Path:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target = output_dir / stamp
        target.mkdir(parents=True, exist_ok=True)

        def run(page: Any) -> dict[str, Any]:
            self._check_url(page)
            report = self._page_obj(page).discovery_report()
            page.screenshot(path=str(target / "screenshot.png"), full_page=True)
            return report

        report = self.worker.call(run)
        (target / "report.json").write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        return target

    def select_week(self, week_ending: date) -> GridSnapshot:
        def run(page: Any) -> GridSnapshot:
            self._check_url(page)
            return self._page_obj(page).select_week(week_ending)

        self.state = SessionState(snapshot=self.worker.call(run))
        return self.state.snapshot  # type: ignore[return-value]

    def preview(self, entries: dict[date, dict[str, int]], problems: dict[date, str], month_dates: set[date]) -> WeekPlan:
        snapshot = self.inspect(self.state.snapshot.week_ending if self.state.snapshot else None)
        plan = plan_week(snapshot, entries, problems, month_dates, self.hours, self.profile)
        self.state.plan = plan
        return plan

    def fill(self, confirmed: set[str]) -> ApplyResult:
        plan = self.state.plan
        if plan is None:
            raise PlanBlockedError("Preview the entries first.")

        def run(page: Any) -> ApplyResult:
            self._check_url(page)
            return apply_plan(self._page_obj(page), plan, confirmed)

        self.state.verification = None
        result = self.worker.call(run)
        self.state.last_fill_hash = plan.plan_hash
        return result

    def verify(self) -> VerificationResult:
        plan = self.state.plan
        if plan is None:
            raise PlanBlockedError("Preview and fill entries first.")

        def run(page: Any) -> VerificationResult:
            self._check_url(page)
            return verify_plan(self._page_obj(page), plan, self.hours)

        self.state.verification = self.worker.call(run)
        return self.state.verification

    def save_draft(self, confirmation: str) -> dict[str, Any]:
        plan, verification = self.state.plan, self.state.verification
        if plan is None or verification is None or not verification.passed:
            raise SubmissionBlockedError("Save Draft requires a passing verification of the current plan.")
        if verification.plan_hash != plan.plan_hash:
            raise SubmissionBlockedError("The verified plan differs from the current plan. Verify again.")

        def run(page: Any) -> dict[str, Any]:
            self._check_url(page)
            xpage = self._page_obj(page)
            recheck = verify_plan(xpage, plan, self.hours)
            if not recheck.passed:
                raise SubmissionBlockedError("Values changed since verification: " + " | ".join(recheck.mismatches))
            return xpage.save_draft(confirmation)

        result = self.worker.call(run)
        self.state.verification = None
        return result


def summarize_changes(plan: WeekPlan) -> dict[str, int]:
    return dict(Counter(c.action for c in plan.changes))
