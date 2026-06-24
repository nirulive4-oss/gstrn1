# Change — Total tax breakup on the TOTAL TAX card (main dashboard)

Make the main-dashboard **TOTAL TAX** card show a Tally-style breakup that
adds up to the card's own figure.

## What to do

- The TOTAL TAX card on the main dashboard is "sales only"
  (₹11,89,877.98 for April) = output tax on SALES invoices, before credit
  notes (txn_type = 'SALES').
- Make that card **clickable**. Clicking it opens a breakup panel using the
  SAME no-scroll view-swap + "← Back to dashboard" button as the other
  drill-throughs.
- The panel shows the Tally-style breakup — each output-tax component by
  rate:
  - CGST @ 2.5%, @ 6%, @ 9% (and any other rate present)
  - SGST @ 2.5%, @ 6%, @ 9%
  - IGST @ each rate present
  - CESS (if any)
  - a final **Total tax** row that equals the card exactly (₹11,89,877.98).

## Source (this is what makes it total correctly)

Use the ACTUAL booked tax from `tax_entries`, NOT taxable × rate:

```sql
SELECT tax_type, tax_rate, SUM(amount) AS amount
FROM tax_entries te
JOIN vouchers v ON v.id = te.voucher_id
WHERE v.company_gstin = ? AND <month/branch filters>
  AND v.is_cancelled = 0
  AND v.txn_type = 'SALES'                 -- sales only, matches the card
  AND te.tax_type IN ('CGST','SGST','IGST','CESS')
GROUP BY tax_type, tax_rate
ORDER BY tax_type, tax_rate;
```

Because it reads the same booked tax the card is summed from and filters to
`txn_type = 'SALES'`, the Total tax row will equal the TOTAL TAX card.

## Display rules

- Hide any component row whose amount is ₹0.
- Indian number format (₹ with lakh/crore commas).
- Output tax ONLY — never include Input CGST/SGST/IGST (ITC).

## Re-import needed

**NO** — display / API change only.
