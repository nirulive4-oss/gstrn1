# Change — Include additional charge ledgers in taxable value

## Problem

Vouchers in Tally can have additional charge ledgers like `Packing Charges`
and `Transport Charge` alongside the main sales ledger. Currently the parser
only picks up the main sales ledger amount as the taxable value, so these
charges are silently ignored — causing the taxable value in the dashboard
to be lower than the actual invoice value in Tally.

## What to do

In `tally_xml_to_db.py`, update the taxable value calculation in
`parse_voucher()` to include **all ledger entries that are not**:
- The party ledger (`ISPARTYLEDGER = YES`)
- A tax ledger (CGST / SGST / IGST / CESS — identified by tax type or
  ledger name pattern)

Any remaining ledger entry (e.g. `Packing Charges`, `Transport Charge`,
`GST Sales`) should have its amount added to the taxable value.

## Logic

```
taxable_value = 0
for each LEDGERENTRIES.LIST:
    if ISPARTYLEDGER == YES → skip (this is the party/debtor)
    if ledger is a tax ledger (CGST/SGST/IGST/CESS) → skip (handled separately)
    else → add amount to taxable_value
```

## Expected result

For a voucher with:
- GST Sales: ₹42,500
- Packing Charges: ₹3,000
- Transport Charge: ₹1,000
- CGST: ₹1,152.5
- SGST: ₹1,152.5
- Party (ABC Stores): ₹48,805 Dr

Taxable value should be: **₹46,500** (42,500 + 3,000 + 1,000)
Not: ₹42,500 (sales ledger only)

## Re-import needed

**YES** — taxable values are stored in the DB. Recreate schema and
re-import all XMLs after this fix.
