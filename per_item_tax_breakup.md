# Change — Per-item tax breakup from RATEDETAILS.LIST (Tally Tax Analysis style)

## Background

The Tally XML contains full per-item GST rate details inside
`RATEDETAILS.LIST` blocks — both inside `ALLINVENTORYENTRIES.LIST` (stock
items) and inside `LEDGERENTRIES.LIST` (charge ledgers like Packing
Charges, Transport Charge). This allows the parser to independently
calculate the expected tax for each line and display a Tally Tax
Analysis-style breakup in the dashboard.

---

## What the XML contains (confirmed)

**Stock items** (`ALLINVENTORYENTRIES.LIST` → `RATEDETAILS.LIST`):
```xml
<STOCKITEMNAME>Saree</STOCKITEMNAME>
<AMOUNT>42500.00</AMOUNT>
<RATEDETAILS.LIST>
  <GSTRATEDUTYHEAD>CGST</GSTRATEDUTYHEAD>
  <GSTRATE>2.50</GSTRATE>
</RATEDETAILS.LIST>
```

**Charge ledgers** (`LEDGERENTRIES.LIST` → `RATEDETAILS.LIST`):
```xml
<LEDGERNAME>Packing Charges</LEDGERNAME>
<AMOUNT>1000.00</AMOUNT>
<RATEDETAILS.LIST>
  <GSTRATEDUTYHEAD>CGST</GSTRATEDUTYHEAD>
  <GSTRATE>9</GSTRATE>
</RATEDETAILS.LIST>
```

---

## What to do in `tally_xml_to_db.py`

### 1. Parse RATEDETAILS.LIST for every line

For each `ALLINVENTORYENTRIES.LIST` and each non-party, non-tax
`LEDGERENTRIES.LIST` block:

- Read all `RATEDETAILS.LIST` blocks inside it
- Extract `GSTRATEDUTYHEAD` (CGST / SGST/UTGST / IGST / Cess) and
  `GSTRATE` value
- Calculate the tax amount for that line:
  ```
  line_cgst = amount * cgst_rate / 100
  line_sgst = amount * sgst_rate / 100
  line_igst = amount * igst_rate / 100
  ```
- Store `rate_source = "ratedetails"` for these entries

### 2. Store per-line calculated tax in a new table `invoice_item_tax`

Add a new table to the schema:

```sql
CREATE TABLE IF NOT EXISTS invoice_item_tax (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    voucher_id INTEGER NOT NULL REFERENCES vouchers(id),
    line_name TEXT,        -- stock item name or ledger name
    line_amount REAL,      -- taxable amount for this line
    cgst_rate REAL,
    sgst_rate REAL,
    igst_rate REAL,
    cess_rate REAL,
    cgst_amount REAL,
    sgst_amount REAL,
    igst_amount REAL,
    cess_amount REAL,
    source_type TEXT       -- 'inventory' or 'ledger'
);
```

### 3. Update F-22 to use calculated values

In `run_validation()`, F-22 should now compare:
- `expected_cgst = SUM(invoice_item_tax.cgst_amount) for this voucher`
- `actual_cgst = SUM(tax_entries.amount WHERE tax_type='CGST') for this voucher`
- If abs(expected - actual) > 1.0 → raise F-22

---

## What to do in `app.py`

- Add `/api/vouchers/<id>/tax-breakup` endpoint that returns the
  `invoice_item_tax` rows for a voucher, ordered by source_type then
  line_name.
- Response format:
```json
{
  "lines": [
    {
      "line_name": "Saree",
      "line_amount": 42500,
      "cgst_rate": 2.5,
      "sgst_rate": 2.5,
      "cgst_amount": 1062.50,
      "sgst_amount": 1062.50,
      "source_type": "inventory"
    },
    {
      "line_name": "Packing Charges",
      "line_amount": 1000,
      "cgst_rate": 9,
      "sgst_rate": 9,
      "cgst_amount": 90.00,
      "sgst_amount": 90.00,
      "source_type": "ledger"
    }
  ],
  "totals": {
    "cgst": 1152.50,
    "sgst": 1152.50,
    "igst": 0,
    "cess": 0
  }
}
```

---

## What to do in `dashboard.html`

In the expanded voucher row (`toggleVoucher()`), after the existing
TAX ENTRIES table, add a **TAX ANALYSIS** section styled like Tally's
Tax Analysis screen:

```
TAX ANALYSIS (calculated from line items)

Item/Charge      Taxable ₹    CGST%   CGST ₹    SGST%   SGST ₹
─────────────────────────────────────────────────────────────
Saree            ₹42,500      2.5%    ₹1,062.50  2.5%  ₹1,062.50
Packing Charges  ₹1,000       9%      ₹90.00     9%    ₹90.00
─────────────────────────────────────────────────────────────
Total            ₹43,500              ₹1,152.50        ₹1,152.50
```

- Fetch from `/api/vouchers/<id>/tax-breakup` when the voucher row
  is expanded.
- Show IGST column only if any line has IGST > 0.
- Show Cess column only if any line has Cess > 0.
- Style the total row bold.
- Label the section clearly as "TAX ANALYSIS" to distinguish from
  the raw "TAX ENTRIES" table above it.

---

## Re-import needed

**YES** — new table `invoice_item_tax` added to schema. Recreate schema
and re-import all XMLs after this fix.

## Import order
1. Browse XML → `sales.xml` → ✅ Recreate schema → Import
2. Browse XML → `credit.xml` → ❌ No recreate → Import
3. Expand Voucher 1 (ABC Stores) → verify TAX ANALYSIS shows:
   - Saree ₹42,500 @ 2.5% → CGST ₹1,062.50
   - Packing Charges ₹1,000 @ 9% → CGST ₹90.00
   - Total CGST ₹1,152.50
4. Verify F-22 is NOT raised (since calculated = actual = ₹1,152.50)
