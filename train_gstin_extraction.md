# Parser Training — Correct Party GSTIN Extraction (All Branches)

## What we found in the XML

Analysis of Swastika Enterprise XML (sales_swastika.xml) confirms:

### Party GSTIN tag
Both Ferrero and Haleon branches store the party GSTIN in ONE consistent
tag at the **voucher root level**:

```xml
<PARTYGSTIN>33AAOFH0023N1ZG</PARTYGSTIN>
```

This tag is present when the party has a valid GSTIN (B2B vouchers).
It is absent when the party has no GSTIN (B2C vouchers).

### Company GSTIN tag (DO NOT use as party GSTIN)
Every voucher also has:
```xml
<CMPGSTIN>33AFBFS6656Q1ZB</CMPGSTIN>
```
This is the **supplier's own GSTIN** — not the party's. Never use this
as the party GSTIN.

### Secondary tag (also present on B2B vouchers)
```xml
<CONSIGNEEGSTIN>33AAOFH0023N1ZG</CONSIGNEEGSTIN>
```
Same value as PARTYGSTIN on B2B vouchers. Can be used as fallback.

### GSTREGISTRATIONNUMBER (inside LEDGERENTRIES.LIST)
This tag exists on some Ferrero vouchers inside the party ledger entry.
It should be used as a **third fallback** only — after PARTYGSTIN and
CONSIGNEEGSTIN.

---

## Correct party GSTIN extraction priority

In `parse_voucher()` in `tally_xml_to_db.py`, extract party GSTIN in
this order (first non-blank value wins):

1. `<PARTYGSTIN>` at voucher root level
2. `<CONSIGNEEGSTIN>` at voucher root level
3. `<GSTREGISTRATIONNUMBER>` inside `LEDGERENTRIES.LIST` where
   `ISPARTYLEDGER = YES`
4. Empty string if none found

**Never use `<CMPGSTIN>` as the party GSTIN.**

---

## Correct F-01 validation logic

After extracting party GSTIN using the above priority:

**Step 1 — Determine if voucher should be B2B**
A voucher is B2B if:
- `PARTYGSTIN` is present and non-blank → definitely B2B
- OR the existing classification logic already marks it B2B

**Step 2 — Validate GSTIN format**
A valid GSTIN must match this exact regex:
```
^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]{1}[1-9A-Z]{1}Z[0-9A-Z]{1}$
```
- 2 digits (state code 01-37)
- 5 uppercase letters (PAN first 5)
- 4 digits (PAN middle)
- 1 uppercase letter (PAN last)
- 1 alphanumeric (entity number)
- Z (fixed)
- 1 alphanumeric (checksum)

**Step 3 — F-01 trigger conditions**
Raise F-01 Error when:

- **Condition A**: Voucher is classified B2B BUT `party_gstin` is blank
  - Message: "B2B invoice — party GSTIN is missing. Party has no GSTIN
    configured in Tally."

- **Condition B**: `party_gstin` is present but does NOT match the
  valid GSTIN regex (catches CUI numbers, store numbers, short codes,
  malformed GSTINs)
  - Message: "B2B invoice — party GSTIN '{actual}' is not a valid
    15-character GSTIN format. Correct it in Tally."

- **Condition C**: `party_gstin` is present, passes length check (15
  chars) but state code (first 2 digits) is not a valid Indian state
  code (01-37)
  - Message: "B2B invoice — party GSTIN '{actual}' has invalid state
    code '{code}'. Valid codes are 01-37."

**DO NOT raise F-01 when:**
- Voucher is classified B2C (no GSTIN expected)
- Voucher is classified as Export (GSTIN not required)
- `party_gstin` is blank AND classification is B2C_SMALL or B2C_LARGE

---

## Expected results after fix (Swastika Apr 2025)

Tally shows 6 vouchers with invalid/missing GSTIN. Our parser should
catch AT LEAST these 6, and possibly more that Tally missed:

| Voucher | Party | Issue |
|---------|-------|-------|
| FR2526613000121 | CHERAN FRESH-CUI1705230001146993 | GSTIN `33EEWPK7946MIZG` invalid format |
| FR2526613000400 | Balaji Medicals-CUI0407180000234172 | GSTIN `33BPSP5015K1ZI` only 14 chars |
| FR2526613000583 | CHERAN FRESH-CUI1705230001146993 | Same invalid GSTIN |
| HAL/25-26/... | Pazhamudir plus-528756 | GSTIN `528756` invalid format |
| HAL/25-26/... | Ebenezer pharmacy-24032 | GSTIN `24032` invalid format |
| HAL/25-26/... | Neem Pharmacy | GSTIN missing (B2B but no GSTIN) |

## Re-import needed

**YES** — party_gstin extraction changes affect stored data and
validation flags. Recreate schema and re-import all XMLs after fix.
