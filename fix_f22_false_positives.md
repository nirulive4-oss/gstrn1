# Fix — F-22 False Positives from Non-Taxable Ledgers

## Root Cause (confirmed from XML analysis)

Voucher `FR2526613000388` example:
- Items: KJT8BLUE50 ₹302.64 + KRT12-30 ₹272.40 + KJT8PINK50 ₹302.64 = ₹877.68
- Ledger: `Others Sales` ₹11.51 (NO GST configured)
- Ledger: `Ro` -₹23.13 (Round off, NO GST)
- Actual CGST recorded: ₹77.97

Tally calculates: ₹877.68 × 9% = ₹79.00 (on items only)
But Tally records: ₹77.97 (different — Tally rounds per-item not per-invoice)

Our parser calculates: (₹877.68 + ₹11.51) × 9% = ₹79.04 (wrong — includes Others Sales)

## The Fix — ONE LINE CHANGE ONLY

In `parse_voucher()`, when a `LEDGERENTRIES.LIST` entry is added to the
`items` list as a charge, it should ONLY be included in taxable value
calculation if it has a GST rate > 0.

**DO NOT change how items are stored in the database.**
**DO NOT change any flag generation logic.**
**DO NOT change any other part of the parser.**

Only change the F-22 expected tax calculation:

When computing `expected_cgst` for F-22 validation, use ONLY:
1. `invoice_items` rows that came from `ALLINVENTORYENTRIES.LIST` (stock items)
2. `invoice_items` rows from `LEDGERENTRIES.LIST` that have a rate > 0

Exclude from F-22 calculation:
- Ledger entries with rate = 0 (like `Others Sales`, `Ro`, `Round Off`)

## Where to make this change

In `run_validation()` in the F-22 section, when querying
`invoice_item_tax` to compute expected CGST/SGST:

Add a filter: `WHERE cgst_rate > 0 OR sgst_rate > 0 OR igst_rate > 0`

This means only lines with an actual GST rate contribute to the
expected tax calculation.

## What this will NOT change

- The taxable_value stored in the DB stays the same
- The invoice_items stored in the DB stay the same  
- The invoice_item_tax stored in the DB stays the same
- Only the F-22 comparison logic changes

## Expected result

F-22 count should drop from 907 to close to Tally's 73.

## Re-import needed

**YES** — validation flags are recalculated during import.
Recreate schema and re-import both Swastika XMLs after this fix.
