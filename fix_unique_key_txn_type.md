# Fix — Include txn_type in voucher unique key to prevent credit note collision

## Problem

The vouchers table unique constraint is currently:
`(company_id, voucher_number, voucher_date)`

When a Sales Register XML and a Credit Note XML are imported for the same
company, a credit note with the same voucher number and date as a sales
voucher gets silently dropped by `INSERT OR IGNORE` — it never makes it
into the DB.

This means credit notes are lost on import whenever their voucher number
and date match an existing sales voucher, which is a valid real-world
scenario.

## Fix

Add `txn_type` to the unique constraint so SALES and CREDIT_NOTE vouchers
with the same number and date are treated as distinct records:

**Change from:**
`UNIQUE (company_id, voucher_number, voucher_date)`

**Change to:**
`UNIQUE (company_id, voucher_number, voucher_date, txn_type)`

## Files to change

- `tally_xml_to_db.py` — update the `CREATE TABLE vouchers` schema
  definition where the unique constraint is declared.

## Re-import needed

**YES** — this is a schema change. Tick **Recreate schema (wipe & reload)**
on the first import after this fix, then import Sales XML, then import
Credit Note XML without Recreate.

## Expected result after fix

```
Vouchers in database : 4
    SALES            : 3
    CREDIT_NOTE      : 1
```
