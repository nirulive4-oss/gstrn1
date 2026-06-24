# Change — F-21 Validation Flag: Mixed GST rates with single tax ledger

## Problem

When a voucher has items at multiple GST rates (e.g. Saree at 2.5% and
Packing Charges at 9%) but the tax is recorded under a single combined
CGST/SGST ledger entry, the dashboard displays the rate of the first/dominant
item (e.g. 2.5%) against the total combined tax amount. This is misleading
because the rate shown does not reflect the actual blended calculation.

Example:
- Saree: ₹42,500 @ 2.5% → CGST ₹1,062.50
- Packing Charges: ₹1,000 @ 9% → CGST ₹90.00
- Tally XML exports ONE combined CGST ledger: ₹1,152.50
- Dashboard shows: CGST 2.5% → ₹1,152.50 ❌ (rate is wrong/misleading)

## What to do

### In `tally_xml_to_db.py`

Add a new validation flag **F-21** with severity **Warning**:

- After parsing all items and tax entries for a voucher, check if the
  voucher has **more than one distinct GST rate across its line items**
  (from `item_gst_rate` in invoice_items).
- If yes, and the tax entries have a **single CGST or SGST ledger entry**
  (not split by rate), raise F-21.

Flag definition:
```
Code    : F-21
Severity: Warning
Message : Mixed GST rates in voucher but tax recorded under a single
          ledger. Rate % shown in dashboard may be inaccurate —
          verify tax breakup in Tally.
```

### In `dashboard.html`

- F-21 should appear in the FLAGS section of the expanded voucher row
  in the Vouchers table, same as all other flags.
- The Warnings KPI count should include F-21 vouchers.

## Re-import needed

**YES** — validation flags are generated during import and stored in the
DB. Recreate schema and re-import all XMLs after this fix.

## Expected result

Voucher 1 (ABC Stores) should show:
```
FLAGS
F-21   Warning   Mixed GST rates in voucher but tax recorded under a
                 single ledger. Rate % shown may be inaccurate.
```
