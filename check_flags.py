import sqlite3
import sys
import re

sys.stdout.reconfigure(encoding='utf-8')
conn = sqlite3.connect('gstr1.db')
conn.row_factory = sqlite3.Row
cur = conn.cursor()

print("=== Validation Flags Count ===")
for r in cur.execute("SELECT COUNT(*) c, severity FROM validation_flags GROUP BY severity").fetchall():
    print(f"Severity: {r['severity']}, Count: {r['c']}")

print("\n=== Testing app.py flags() logic ===")
rows = cur.execute("""SELECT f.id, f.flag_code, f.severity, f.description, f.is_resolved,
                   f.voucher_number, v.party_name, v.branch,
                   v.total_invoice_amount, v.id AS voucher_id, v.voucher_date, v.party_gstin, v.voucher_type
            FROM validation_flags f JOIN vouchers v ON v.id=f.voucher_id
            WHERE f.flag_code = 'F-22'
            ORDER BY (f.severity='Error') DESC, (f.severity='Warning') DESC,
                     f.flag_code, f.id""").fetchall()

print(f"Fetched {len(rows)} rows for flags API simulation.")
data = []
for r in rows:
    d = dict(r)
    desc = d["description"]
    fc = d["flag_code"]
    
    item_name = ""
    field_name = ""
    expected_value = ""
    actual_value = ""
    
    m = re.search(r"'([^']+)'", desc)
    if m:
        item_name = m.group(1)
        
    if fc == "F-22":
        field_name = "tax_amount"
        m_f22 = re.search(
            r"Tally auto-computed tax of ₹([0-9.]+) from line items \(Taxable: ₹([0-9.]+)\) but ₹([0-9.]+) was recorded.*Difference: ₹([0-9.]+)\)\. "
            r"\[CGST: ([^|]+) \| comp: ([0-9.]+) \| act: ([0-9.]+) \| diff: ([0-9.]+)\] "
            r"\[SGST: ([^|]+) \| comp: ([0-9.]+) \| act: ([0-9.]+) \| diff: ([0-9.]+)\]", desc)
        if m_f22:
            expected_value = f"₹{m_f22.group(1)}"
            actual_value = f"₹{m_f22.group(3)}"
            d["expected_tax"] = f"(-){m_f22.group(1)}"
            d["taxable_amount"] = f"(-){m_f22.group(2)}"
            d["modified_tax"] = f"(-){m_f22.group(3)}"
            d["diff_tax"] = f"(-){m_f22.group(4)}"
            d["cgst_part"] = m_f22.group(5).strip()
            d["cgst_expected"] = f"(-){m_f22.group(6)}"
            d["cgst_modified"] = f"(-){m_f22.group(7)}"
            d["cgst_diff"] = f"(-){m_f22.group(8)}"
            d["sgst_part"] = m_f22.group(9).strip()
            d["sgst_expected"] = f"(-){m_f22.group(10)}"
            d["sgst_modified"] = f"(-){m_f22.group(11)}"
            d["sgst_diff"] = f"(-){m_f22.group(12)}"
        else:
            print("F-22 regex match failed for:", desc)

conn.close()
print("Test completed successfully.")




