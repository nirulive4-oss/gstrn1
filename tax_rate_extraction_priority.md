# Tax Rate Extraction Priority Flow Fix

This document specifies the prioritized extraction flow for tax rates from the Tally XML export in [tally_xml_to_db.py](file:///d:/projects/gstrn1_webapp/tally_xml_to_db.py).

## Priority Flow

For each tax entry found in `<LEDGERENTRIES.LIST>` (e.g. CGST, SGST, IGST, CESS):

1. **Priority 1: Ledger Level**
   - Check if `<GSTRATE>` exists directly as a child tag inside `<LEDGERENTRIES.LIST>`.
   - Check if `<GSTRATE>` exists nested inside `<RATEDETAILS.LIST>` within the `<LEDGERENTRIES.LIST>`.

2. **Priority 2: Item/Inventory Level**
   - If the rate is not found at the ledger level (is `0.0`), check inside `<ALLINVENTORYENTRIES.LIST>` or `<INVENTORYENTRIES.LIST>` at the item level.
   - Scan for `<RATEDETAILS.LIST>` inside each inventory item where the `<GSTRATEDUTYHEAD>` matches the tax entry type:
     - `CGST` matches `"CGST"`
     - `SGST` matches `"SGST"` or `"UTGST"`
     - `IGST` matches `"IGST"`
     - `CESS` matches `"CESS"`
   - Use the first non-zero `<GSTRATE>` found for that matching tax head.

3. **Priority 3: Ledger Name Fallback**
   - If the rate remains `0.0`, fall back to extracting the rate from the ledger name itself (e.g. `CGST@9%` -> `9.0`, `SGST@6%` -> `6.0`).

## Expected Result

This ensures that even when tax ledger names are generic (e.g. `Cgst`, `SGST`) and do not contain explicit rates, the parser correctly identifies the rates from either the ledger rate details or the inventory item rate details before resorting to the generic ledger name.
