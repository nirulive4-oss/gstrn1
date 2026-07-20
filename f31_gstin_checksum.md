# Change — F-31 GSTIN Checksum Validation

## Background

Every GSTIN has 15 characters. The last character (position 15) is a
**checksum digit** — mathematically derived from the first 14 characters
using a standard algorithm defined by the GST department. This means:

- A valid GSTIN's last character is never random — it is always
  predictable from the first 14 characters
- If someone types a GSTIN incorrectly (even one character wrong), the
  checksum will fail
- A made-up or fabricated GSTIN will almost always fail checksum
- This check works entirely offline — no internet or GST portal needed
- This is the same check Tally performs internally

## The Checksum Algorithm

```python
def validate_gstin_checksum(gstin: str) -> bool:
    """
    Validates the checksum (last character) of a 15-character GSTIN.
    Returns True if checksum is valid, False otherwise.
    """
    if not gstin or len(gstin) != 15:
        return False

    # Character set used in GSTIN (0-9, A-Z = values 0-35)
    CHARS = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ'

    factor = 2
    total = 0

    for i in range(14):  # Process first 14 characters
        char = gstin[i].upper()
        if char not in CHARS:
            return False

        code_point = CHARS.index(char)
        digit = factor * code_point

        # Sum the digits of the product (e.g. 23 → 2+3=5)
        digit = (digit // 36) + (digit % 36)
        total += digit

        # Alternate factor between 1 and 2
        factor = 1 if factor == 2 else 2

    # Calculate expected checksum character
    checksum_value = (36 - (total % 36)) % 36
    expected_checksum = CHARS[checksum_value]

    # Compare with actual last character
    return gstin[14].upper() == expected_checksum
```

## What to do in `tally_xml_to_db.py`

### 1. Add the checksum function
Add `validate_gstin_checksum()` as a utility function near the top of
the file (after imports, before main parser logic).

### 2. Add F-31 validation flag

In `run_validation()`, after F-01 checks, add F-31:

**Trigger condition:**
- Voucher has a `party_gstin` that is present
- AND passes the 15-character format check (F-01 did not fire)
- AND `validate_gstin_checksum(party_gstin)` returns False

**Severity:** Error

**Message:**
`"GSTIN '{gstin}' has an invalid checksum digit — this GSTIN does not
exist or was entered incorrectly in Tally. Verify on the GST portal
(https://www.gst.gov.in) and correct in Tally masters."`

**DO NOT raise F-31 when:**
- F-01 already fired for this voucher (format already invalid)
- `party_gstin` is blank (F-01 or no issue)
- Voucher is B2C (no GSTIN expected)

### 3. Update F-01 and F-31 to be mutually exclusive
- F-01 fires when GSTIN is missing OR wrong format/length
- F-31 fires when GSTIN passes format but fails checksum
- A voucher should never have both F-01 and F-31

---

## Expected results after fix (Swastika Apr 2025)

| Voucher | Party | GSTIN | Expected flag |
|---------|-------|-------|---------------|
| FR2526613000662 | Neem Pharmacy | `33AASFN0328L1ZW` | F-31 (checksum invalid) |
| Others with valid format but wrong checksum | — | — | F-31 |

---

## Re-import needed

**YES** — new validation flag added. Recreate schema and re-import all
XMLs after this fix.

---

## Fix in Tally

When F-31 fires, auditor should:
1. Go to **GST portal → Search Taxpayer → Search by GSTIN**
   (https://www.gst.gov.in/commonhome)
2. Enter the GSTIN to verify if it exists
3. If invalid → **Gateway of Tally → Accounts Info → Ledgers →
   Alter → {party name} → correct the GSTIN**
4. Re-export XML and re-import in launcher
