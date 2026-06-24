import sqlite3
import sys

sys.stdout.reconfigure(encoding='utf-8')
conn = sqlite3.connect('gstr1.db')
c = conn.execute("SELECT COUNT(*) FROM invoice_item_tax WHERE source_type='ledger'").fetchone()[0]
print('Ledger charges:', c)
