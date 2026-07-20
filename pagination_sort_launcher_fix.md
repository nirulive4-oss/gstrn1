# Change — Pagination, Sorting, and Launcher Progress Bar Fix

---

## Change 1 — Pagination in GSTR-1 Return View

### Problem
When a client has many customers (e.g. 300+ B2B customers), the return
view loads all rows at once making it slow and hard to navigate.

### What to do in `dashboard.html`

- In the **B2B — 4A** grouped customer table, add pagination:
  - Show **25 customers per page** (one page = 25 grouped customer rows)
  - Add **Previous** and **Next** buttons below the table
  - Show page indicator: `Page 1 of 12 (301 customers)`
  - Previous is disabled on page 1, Next is disabled on last page
  - When a customer row is expanded (drill-down), collapsing and
    re-paginating should work correctly
- Apply the same pagination to **B2C Small — 7** and **B2C Large — 5A**
  grouped Place of Supply rows (though these are usually fewer rows,
  still apply for consistency)
- The existing customer search box should search across ALL pages,
  not just the current page — when search is active, show all matching
  results without pagination
- CSV export always exports ALL records regardless of current page

### Re-import needed
**NO** — display change only.

---

## Change 2 — Sortable columns in GSTR-1 Return View

### What to do in `dashboard.html`

- In the **B2B — 4A** grouped customer table, make these columns
  sortable by clicking the header:
  - **Customer Name** — sort A-Z / Z-A (alphabetical)
  - **Total ₹** — sort high-to-low / low-to-high
  - **Invoices** — sort high-to-low / low-to-high
- Show a sort indicator arrow in the header (↑ ascending, ↓ descending)
- Default sort: **Total ₹ descending** (highest value customer first —
  same as current behavior)
- Clicking the same column again toggles sort direction
- Clicking a different column sorts by that column descending first
- Sort applies across all pages (not just current page)
- Sort state resets when client/month/branch changes

### Re-import needed
**NO** — display change only.

---

## Change 3 — Launcher progress bar fix

### Problem
The green progress bar in the launcher stays permanently visible after
import is complete. It should only show during active import/validation
and disappear when done.

### What to do in the launcher UI code (`launcher.py` or the launcher
HTML/JS if it is an embedded webview)

- **Show** the progress bar only when import is actively running
  (after clicking "Import XML" button)
- **Animate** it during import (e.g. indeterminate progress or
  incrementing based on log output)
- **Hide** the progress bar completely when:
  - Import completes successfully ("Import complete ✓" in log)
  - Import fails with an error
  - Validation completes ("Validation complete ✓" in log)
- Optionally show a brief "✓ Done" state for 2 seconds before hiding,
  so the user knows it finished
- The bar should NOT be visible when the launcher first opens
- The bar should NOT persist after completion

### Re-import needed
**NO** — launcher UI change only.

---

## Summary

| Change | Files | Re-import |
|--------|-------|-----------|
| 1. Pagination in return view | `dashboard.html` | No |
| 2. Sortable columns | `dashboard.html` | No |
| 3. Launcher progress bar | `launcher.py` | No |
