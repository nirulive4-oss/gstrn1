# Change — F-22 Update: Also flag manual GST override (ISGSTOVERRIDDEN)

## Background

F-22 currently triggers when the parser's calculated tax differs from
Tally's recorded tax by more than ₹1. But Tally also explicitly marks
vouchers where the tax was manually overridden via the
`<ISGSTOVERRIDDEN>` field in the XML. Both cases mean the tax cannot
be trusted and must be verified.

---

## What to do in `tally_xml_to_db.py`

### 1. Parse ISGSTOVERRIDDEN from the voucher XML

In `parse_voucher()`, read the `<ISGSTOVERRIDDEN>` tag from the voucher:
```xml
<ISGSTOVERRIDDEN>Yes</ISGSTOVERRIDDEN>
```
- If value is `Yes` → set a flag `gst_overridden = True`
- If value is `No` or missing → `gst_overridden = False`

### 2. Update F-22 trigger conditions

In `run_validation()`, raise F-22 Error if **either** condition is true:

**Condition A — Manual override detected:**
- `ISGSTOVERRIDDEN = Yes`
- Message: `"GST amount was manually overridden in Tally. Tax values
  cannot be trusted — verify and correct the voucher in Tally."`

**Condition B — Tax calculation mismatch:**
- abs(expected_cgst - actual_cgst) > 1.0
  OR abs(expected_sgst - actual_sgst) > 1.0
  OR abs(expected_igst - actual_igst) > 1.0
- Message: `"Tax amount mismatch — calculated tax from line items
  differs from recorded tax in Tally. Expected CGST: ₹X, Actual: ₹Y.
  Verify and correct the voucher in Tally."`

**Condition A+B — Both true simultaneously:**
- Message: `"GST manually overridden AND tax amount mismatch detected.
  Expected CGST: ₹X, Actual: ₹Y. Correct the voucher in Tally."`

### 3. Store gst_overridden in vouchers table

Add a new column `gst_overridden INTEGER DEFAULT 0` (0=No, 1=Yes) to
the `vouchers` table so it can be queried independently if needed.

---

## What to do in `dashboard.html`

In the TAX ANALYSIS section of the expanded voucher row:
- If F-22 is present, show a red note below the Total row:
  ```
  ⚠ Tax mismatch detected. Dashboard shows corrected calculated values.
    Tally recorded: CGST ₹X | Correct: CGST ₹Y
  ```
- The TAX ANALYSIS table should always show the **parser's calculated
  values** (from RATEDETAILS), not Tally's ledger amounts — so the
  auditor always sees the correct numbers regardless of what Tally has.

---

## Re-import needed

**YES** — new column `gst_overridden` added to vouchers table. Recreate
schema and re-import all XMLs after this fix.
