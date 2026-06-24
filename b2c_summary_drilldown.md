# Change — Drill-down on B2C summary rows (keep the filing format, reveal the invoices)

The B2C-small (Table 7) and B2C-large (Table 5A) tabs are summarised by
Place of Supply + rate, with no customer names — and that summary is the
correct GSTR-1 filing format, so **do not change the summary rows
themselves.** Just add a drill-down so the user can see the individual
invoices behind a summary row for their own checking.

---

## What to do

- On the **B2C Small — 7** and **B2C Large — 5A** tabs, make each summary
  row (e.g. the "Tamil Nadu" Place-of-Supply row) **clickable / expandable**
  — the same expand-to-invoices pattern already used for the B2B customer
  rows.
- Clicking a summary row reveals the **individual invoices that make up
  that row**, showing: party name, voucher no, date, taxable, CGST, SGST,
  IGST, CESS, total. Clicking again collapses it.
- The **summary row stays exactly as it is** (Place of Supply + invoice
  count + totals). The invoices appear *beneath* it as a drill-down — the
  top-level filing format is untouched.

## Where the data comes from

The invoices behind a summary row are the vouchers in that classification
with the same grouping key:

- B2C Small: `gst_classification = 'B2C_SMALL'` AND same `place_of_supply`
  (and same rate, if the summary row is rate-specific).
- B2C Large: `gst_classification = 'B2C_LARGE'` AND same `place_of_supply`
  (and rate).

Filter by the current company + month + branch, and `is_cancelled = 0`,
exactly like the rest of the return view. Reuse the existing voucher-level
query / endpoint (the same one the Vouchers table uses) — no new data is
needed.

## Keep in mind

- This is review-only transparency. When the return is actually filed /
  exported, the B2C-small and B2C-large output must remain the summarised
  format — the drill-down is on-screen only.
- Apply the same expand control styling as the B2B rows so it feels
  consistent.

## Re-import needed

**NO** — display / API change only. The data is already imported.
