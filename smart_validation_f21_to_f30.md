# Change — Comprehensive Smart Validation Flags (F-21 to F-30)

## Philosophy

The parser must proactively flag ALL data quality issues without waiting
for manual discovery. Every flag must be meaningful — only raise when
something is genuinely wrong or needs attention. No redundant flags.

## Existing flags F-01 to F-20 (DO NOT CHANGE)

| Flag | Severity | Description |
|------|----------|-------------|
| F-01 | Error    | B2B GSTIN missing or not 15 chars |
| F-02 | Warning  | GSTIN state code vs place of supply mismatch |
| F-03 | Warning  | Duplicate voucher number under same company |
| F-04 | Warning  | Invoice date outside selected period |
| F-05 | Error    | Both IGST and CGST+SGST present |
| F-06 | Error    | IGST on intra-state supply |
| F-07 | Error    | CGST/SGST on inter-state supply |
| F-08 | Warning  | Export/zero-rated but IGST is zero |
| F-09 | Info     | Export missing shipping bill/port |
| F-10 | Error    | Tax exceeds invoice value |
| F-11 | Error    | B2C interstate over 2.5L but classified small |
| F-12 | Warning  | Taxable supply but HSN blank |
| F-13 | Warning  | HSN fewer than 4 digits |
| F-14 | Warning  | Tax rate not a standard GST slab |
| F-15 | Error    | Mandatory field blank |
| F-16 | Warning  | Reverse charge but party GSTIN missing |
| F-17 | Warning  | Same voucher number in more than one branch |
| F-18 | Info     | E-commerce but operator GSTIN missing |
| F-19 | Info     | Line item with zero taxable amount |
| F-20 | Info     | GST status uncertain in Tally |

---

## New flags to implement

---

### F-21 — REMOVED
Was: Mixed GST rates with single ledger. Now handled by TAX ANALYSIS
section + F-22. Remove entirely.

---

### F-22 — Tax amount mismatch or manual GST override
**Severity: Error**

Trigger when EITHER:

**Condition A — Manual override:**
- `<ISGSTOVERRIDDEN>Yes</ISGSTOVERRIDDEN>` on the voucher
- Message: `"GST amount was manually overridden in Tally. Tax values
  cannot be trusted — verify and correct the voucher in Tally."`

**Condition B — Calculated ≠ recorded:**
- Parser calculates expected tax from RATEDETAILS per line item
- Compares with actual CGST/SGST/IGST ledger amounts
- If abs(expected - actual) > ₹1.00 for any tax head
- Message: `"Tax amount mismatch — calculated CGST ₹{expected} from
  line items but Tally recorded ₹{actual}. Verify in Tally."`

**Condition A+B — Both true:**
- Message: `"GST manually overridden AND tax mismatch detected.
  Expected CGST ₹{expected}, recorded ₹{actual}."`

**DO NOT raise F-22 when:**
- Calculated = actual (even with mixed rates — that's fine)
- Rate is 0% and charge is genuinely exempt/not taxable

---

### F-23 — Charge ledger GST-applicable but no rate configured
**Severity: Error**

Trigger when a non-party, non-tax ledger entry (e.g. Transport Charge,
Packing Charges) has:
- `<GSTAPPROPRIATETO>` = `"Services"` or `"Goods"` (GST applicable)
- AND RATEDETAILS is empty or all rates are 0

Message: `"Charge ledger '{ledger_name}' is marked GST-applicable
but has no GST rate configured. Set the rate in Tally and re-import."`

**DO NOT raise F-23 when:**
- GSTAPPROPRIATETO is blank or Not Applicable (genuinely exempt)
- Rate is correctly set to 0% intentionally

---

### F-24 — Charge ledger with no GST configuration at all
**Severity: Warning**

Trigger when a non-party, non-tax ledger entry has:
- No `<GSTAPPROPRIATETO>` tag OR value is blank/Not Applicable
- AND the ledger name suggests it could be taxable
  (contains words like: charge, charges, freight, transport, packing,
  handling, loading, delivery, shipping, service, fee, fees)

Message: `"Charge ledger '{ledger_name}' has no GST configuration.
Confirm if GST applies and configure in Tally if needed."`

**Rationale:** Catches cases where the user forgot to configure GST
on a charge ledger entirely, as opposed to F-23 which catches
configured-but-no-rate.

---

### F-25 — Rate source unreliable (fallback used)
**Severity: Warning**

Trigger when the tax rate for a line item was obtained from a
low-reliability source in the priority chain:
- Source = `"ledger_name"` (parsed from ledger name string)
- Source = `"none"` (no rate found, defaulted to 0)

Message: `"Tax rate for '{item_name}' could not be confirmed from
Tally masters — rate was inferred from ledger name or defaulted to 0.
Verify the GST rate configuration in Tally."`

**DO NOT raise F-25 when:**
- Source is ledger_account, ledger_group, item, item_group, voucher,
  or ratedetails (all reliable sources)

---

### F-26 — Invoice total does not balance
**Severity: Error**

Trigger when:
- Party ledger amount (Dr) ≠ sum of all other ledger amounts (Cr)
- Difference > ₹1.00

Message: `"Invoice does not balance — party amount ₹{party} but
sum of sales + charges + tax = ₹{calculated}. Check voucher in Tally."`

**Rationale:** Catches corrupted or incomplete XML exports.

---

### F-27 — Credit note but no original invoice reference
**Severity: Warning**

Trigger when:
- `txn_type = 'CREDIT_NOTE'`
- No original invoice number/date reference found in the voucher
  (`<REFERENCEDETAILS>` or `<ORIGINVOICEDETAILS>` is empty)

Message: `"Credit note has no original invoice reference. Link the
original invoice in Tally for proper GSTR-1 Table 9B filing."`

---

### F-28 — Place of supply missing or invalid
**Severity: Error**

Trigger when:
- `<PLACEOFSUPPLY>` is blank or missing
- AND voucher is taxable (has CGST/SGST/IGST entries)

Message: `"Place of supply is missing. B2B/B2C classification and
IGST vs CGST/SGST determination cannot be made without it."`

**Note:** F-15 covers mandatory fields generally; F-28 is specific to
place of supply because it affects classification directly.

---

### F-29 — HSN code on charge ledger
**Severity: Info**

Trigger when a non-party, non-tax ledger entry (charge) has an HSN
code configured but the HSN is for goods (starts with chapters 1-97)
while the charge type is Services (SAC codes start with 99).

Message: `"Charge ledger '{ledger_name}' has a goods HSN code but
is classified as a service. Verify HSN/SAC in Tally."`

---

### F-30 — Large invoice with no e-invoice reference
**Severity: Info**

Trigger when:
- Invoice value > ₹5,00,000 (5 lakh)
- AND `<IRNJSONEXPORTED>No</IRNJSONEXPORTED>` (no e-invoice generated)
- AND company GSTIN is present (registered company)

Message: `"Invoice value exceeds ₹5L but no e-invoice (IRN) found.
Verify if e-invoicing is applicable for this company."`

---

## Implementation notes

### In `tally_xml_to_db.py`

- Add all new flags to `run_validation()` in order F-22 to F-30.
- F-22, F-23, F-24, F-25, F-26 require data from the import phase
  (RATEDETAILS, GSTAPPROPRIATETO, ledger amounts) — store any
  needed intermediate values during `parse_voucher()` and use them
  in validation.
- F-27 requires checking `ORIGINVOICEDETAILS.LIST` in the voucher XML.
- F-28, F-29, F-30 can be checked from existing stored columns.
- Remove F-21 entirely.

### Priority

Implement in this order (most impactful first):
1. F-22 (tax mismatch / override) — highest priority
2. F-23 (charge GST applicable but no rate)
3. F-26 (invoice doesn't balance)
4. F-28 (place of supply missing)
5. F-27 (credit note no reference)
6. F-24 (charge no GST config)
7. F-25 (rate source unreliable)
8. F-29 (HSN/SAC mismatch)
9. F-30 (large invoice no e-invoice)

## Re-import needed

**YES** — validation flags are generated during import. Recreate schema
and re-import all XMLs after implementing these flags.
