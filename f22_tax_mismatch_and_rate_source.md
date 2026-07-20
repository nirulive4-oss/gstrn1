# Change — F-22 Tax Mismatch Flag + Tax Rate Source Tracking

---

## Change A — F-22 Validation Flag: Tax amount mismatch

### Problem

The parser knows each item's value and GST rate. It can independently
calculate the expected CGST/SGST/IGST for a voucher. If the actual tax
ledger amounts recorded in Tally differ from the calculated amounts, it
means the tax was entered incorrectly in Tally and needs correction.

### What to do in `tally_xml_to_db.py`

After parsing all items and tax entries for a voucher:

1. Calculate **expected tax** from line items:
   ```
   expected_cgst = sum(item.amount * item.cgst_rate / 100) for all items
   expected_sgst = sum(item.amount * item.sgst_rate / 100) for all items
   expected_igst = sum(item.amount * item.igst_rate / 100) for all items
   ```

2. Compare with **actual tax** from ledger entries (already stored in
   `tax_entries`):
   ```
   actual_cgst = sum of all CGST ledger amounts in this voucher
   actual_sgst = sum of all SGST ledger amounts in this voucher
   actual_igst = sum of all IGST ledger amounts in this voucher
   ```

3. If the difference between expected and actual exceeds **₹1.00**
   (to allow for rounding), raise **F-22**:

Flag definition:
```
Code    : F-22
Severity: Error
Message : Tax amount mismatch — calculated tax from line items differs
          from recorded tax in Tally. Expected CGST: ₹X, Actual: ₹Y.
          Verify and correct the voucher in Tally.
```

---

## Change B — Tax rate source tracking

### Problem

The parser uses a priority chain to find the GST rate (ledger account →
ledger group → item → item group → voucher → ledger name fallback).
Currently the source level is not stored anywhere, so the dashboard
cannot show where the rate came from — making it hard to audit or debug
rate issues.

### What to do in `tally_xml_to_db.py`

- Add a new column **`rate_source`** (TEXT) to the `tax_entries` table.
- When storing a tax entry, record which level the rate was found at.
  Use these string values:
  - `"ledger_account"` — rate from GSTRATE on the tax ledger itself
  - `"ledger_group"` — rate from the ledger's group
  - `"item"` — rate from GSTRATE on the stock item
  - `"item_group"` — rate from the stock item's group (e.g. "Stock Group - Silk Saree")
  - `"voucher"` — rate from GSTRATE at the voucher root level
  - `"ledger_name"` — rate parsed from ledger name (e.g. CGST@9%)
  - `"none"` — no rate found, defaulted to 0

### What to do in `app.py`

- In `/api/vouchers/<id>`, include `rate_source` in the tax entries
  returned for the expanded voucher detail view.

### What to do in `dashboard.html`

- In the expanded voucher row's **Tax Entries** table, add a
  **Source** column showing where the rate came from.
- Display it in a subtle style (e.g. grey small text), like Tally's
  Tax Analysis screen shows:
  `"Source of GST Rate Details: Stock Group - Silk Saree"`
- Examples:
  - `Item group (Stock Group - Silk Saree)`
  - `Ledger account`
  - `Ledger name (CGST@9%)`

---

## Re-import needed

**YES** — both changes affect the DB schema (`rate_source` column) and
validation flags. Recreate schema and re-import all XMLs after this fix.

## Import order
1. Browse XML → `sales.xml` → ✅ Recreate schema → Import
2. Browse XML → `credit.xml` → ❌ No recreate → Import
3. Verify Voucher 1 (ABC Stores) shows F-22 Error with expected vs
   actual tax amounts.
4. Verify Tax Entries table in expanded voucher shows Source column.
