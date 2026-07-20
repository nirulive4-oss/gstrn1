# Changes — return view (group + drill + search) and pivot the tax breakup

Apply all three to the existing app. All are display / API changes —
**no re-import** needed.

---

## Change A — Group the GSTR-1 Return View by customer, drill to invoices

In the GSTR-1 Return View tabs that list individual invoices (mainly
**B2B — 4A**, which has 464 rows), group the rows by **customer** instead
of showing one row per invoice.

- Group key: party GSTIN + party name. One row per customer, showing the
  invoice count and the summed Taxable, IGST, CGST, SGST, CESS, Total.
- Sort customers by Total descending (biggest first).
- **Drill-through:** clicking a customer row expands to show that
  customer's individual invoices beneath it (voucher no, date, GSTIN,
  place of supply, branch, taxable, taxes, total). Clicking again
  collapses it. (An inline expand/collapse is fine — it does not need to
  swap the whole view.)
- Export CSV keeps exporting the invoice-level rows.
- B2C Small (7) is already summarised (no party level) — leave it as-is if
  customer grouping does not apply.

## Change B — Customer search box in the Return View

Add a **search input** above the return-view table.

- As the user types, filter to customers whose **party name OR GSTIN**
  contains the typed text (case-insensitive, live as they type).
- Works on the grouped view (filters which customers show). Clearing the
  box restores the full list.
- Label it e.g. "Search customer…", placed just above the table / tabs.

## Change C — Pivot the Tally-style tax breakup table

Change the **"Tally-style breakup"** table (currently
Component | Rate | Amount) into a matrix so each rate's total is one row:

- **Rows = GST rate** (6%, 9%, … — whatever rates are present).
- **Columns = CGST, SGST, IGST, CESS, Total.**
- Each cell = the tax amount for that rate + component, taken from the
  same source as now (`tax_entries`, grouped by `tax_rate` and
  `tax_type`).
- **Total column** = the row's total tax (the total at that rate).
- **Total row** at the bottom must still equal the figure above
  (e.g. ₹11,89,877.98).
- Hide a column that is entirely zero (so IGST/CESS disappear for this
  client) and hide a rate row that is entirely zero.
- Apply this new layout everywhere the Tally-style breakup appears: the
  TOTAL TAX card drill and the Sales Summary amount-card drills.

Example (this client, April — IGST/CESS all zero, so hidden):

| Rate | CGST | SGST | Total |
|------|------|------|-------|
| 6%   | ₹43,202.69   | ₹43,202.69   | ₹86,405.38    |
| 9%   | ₹5,51,736.30 | ₹5,51,736.30 | ₹11,03,472.60 |
| **Total** | **₹5,94,938.99** | **₹5,94,938.99** | **₹11,89,877.98** |

Note on IGST: CGST/SGST are half-rates (6/9) while IGST is the full rate
(12/18), so any IGST sits on its own rate row. This client has ₹0 IGST so
only the 6% and 9% rows show. (If you later want IGST folded onto the same
row as the matching CGST/SGST slab, that's a small follow-up — ask.)

---

## Re-import needed

**NO** for all three — display / API changes only.
