# Change — Total tax breakup (Tally-style) in the drill-through

Apply this to the existing app, after the earlier three changes are done.
It adds a Tally-style total tax breakup to the tax drill-through panel.

---

## What to add

In the tax drill-through panel (the view reached by clicking an amount
card), add a new section **below the existing tiles**, alongside the
rate-wise slab table. Title it: **"Total tax breakup (by ledger rate)"**.

It lists each OUTPUT-tax component at its own rate, like Tally's
Duties & Taxes summary:

| Component | Rate | Amount |
|-----------|------|--------|
| CGST | 2.5% | … |
| CGST | 6%   | … |
| CGST | 9%   | … |
| SGST | 2.5% | … |
| SGST | 6%   | … |
| SGST | 9%   | … |
| IGST | (each rate present, e.g. 12%) | … |
| CESS | (if any) | … |
| **Total tax** | | **= Total GST tile** |

(Show whatever rates actually exist in the data — do not hardcode the
list. If a 14%/28% or other rate appears, include it.)

## Output tax ONLY — exclude input credit (ITC)

This dashboard is GSTR-1 (outward supplies). Do NOT include any
**Input CGST / Input SGST / Input IGST** amounts — those are input tax
credit and belong to GSTR-3B / 2B, not GSTR-1. The parser only imports
sales and credit-note vouchers, so input-tax ledgers should not be
present; if any ever appear, exclude them. Only use tax_type values
CGST, SGST, IGST, CESS.

## Where the data comes from

Group the `tax_entries` rows for the selected figure by
`(tax_type, tax_rate)` and sum `amount`:

```sql
SELECT tax_type, tax_rate, SUM(amount) AS amount
FROM tax_entries te
JOIN vouchers v ON v.id = te.voucher_id
WHERE v.company_gstin = ? AND <month/branch filters> AND v.is_cancelled = 0
  AND te.tax_type IN ('CGST','SGST','IGST','CESS')
GROUP BY tax_type, tax_rate
ORDER BY tax_type, tax_rate;
```

Compute it for **sales**, **credit_note**, and **net_sales** (net =
sales − credit_note, same rule as the other figures). The drill-through
shows the block for whichever card was clicked.

Add it to the `/api/sales-summary` response as a `tax_components` block:

```json
"tax_components": {
  "sales": [
    {"tax_type":"CGST","rate":2.5,"amount":0.0},
    {"tax_type":"CGST","rate":6,"amount":0.0},
    {"tax_type":"CGST","rate":9,"amount":0.0},
    {"tax_type":"SGST","rate":2.5,"amount":0.0},
    {"tax_type":"SGST","rate":6,"amount":0.0},
    {"tax_type":"SGST","rate":9,"amount":0.0},
    {"tax_type":"IGST","rate":12,"amount":0.0}
  ],
  "credit_note": [ ... ],
  "net_sales":   [ ... ]
}
```

**Data note:** this relies on `tax_entries.tax_rate` being populated. If
the parser did not capture the rate per tax ledger, derive it from the
ledger name (e.g. "CGST@9%" → 9, "CGST@2.50%" → 2.5) when importing.

## Display rules

- Hide any component row whose amount is ₹0 (same as the earlier
  "hide zero rows/tiles" change).
- Format amounts in Indian style (₹ with lakh/crore commas).
- The "Total tax" row must reconcile to the Total GST tile.

## Re-import needed

**NO** — computed from data already imported (API + display change only),
UNLESS the parser was not capturing `tax_rate` per tax ledger. If you have
to change the parser to capture the rate, then clear the tables and
re-import as in the earlier branch change.
