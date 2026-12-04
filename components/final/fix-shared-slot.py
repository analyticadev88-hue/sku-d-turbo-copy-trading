# Fix the shared slot: move one account to its own (fresh) slot folder.
# The launch after this rebuilds the new slot from the master automatically.
#
# Run on the server:
#   python C:\skud\final\fix-shared-slot.py
import re
import sqlite3
import time
from pathlib import Path

DB = Path(r"C:\skud\final\data\skud.sqlite3")
TERMINALS_DIR = Path(r"C:\skud\terminals")
MOVE_LOGIN = "41739107"  # the starved account; 101454550 keeps Slot016 untouched

conn = sqlite3.connect(DB, timeout=30)
conn.row_factory = sqlite3.Row

# Back up the database before any write (online backup API - WAL-safe).
backup_path = DB.with_name(DB.stem + "-backup-" + time.strftime("%Y%m%d-%H%M%S") + ".sqlite3")
backup_conn = sqlite3.connect(backup_path)
conn.backup(backup_conn)
backup_conn.close()
print(f"Database backup written: {backup_path}")

row = conn.execute("SELECT login, folder_path, is_active FROM accounts WHERE login=?",
                   (MOVE_LOGIN,)).fetchone()
if not row:
    raise SystemExit(f"Account {MOVE_LOGIN} not found.")
print(f"{MOVE_LOGIN} currently on: {row['folder_path']}")

used = {r["folder_path"] for r in
        conn.execute("SELECT folder_path FROM accounts WHERE folder_path != ''").fetchall()}
used_disk = {str(p) for p in TERMINALS_DIR.glob("Slot*")}

# First slot number not used by any account row and not present on disk.
number = 1
while True:
    candidate = str(TERMINALS_DIR / f"Slot{number:03d}")
    if candidate not in used and candidate not in used_disk:
        break
    number += 1

conn.execute("UPDATE accounts SET folder_path=?, updated_at=? WHERE login=?",
             (candidate, time.time(), MOVE_LOGIN))
conn.commit()
conn.close()

print(f"Moved {MOVE_LOGIN} to: {candidate}")
print()
print("Next steps:")
print(f"  1. In the admin Connected tab, tap 'Wake & recheck funds' on {MOVE_LOGIN}")
print("     (or run: start-bridge-batch.ps1 -Single -Login " + MOVE_LOGIN + ")")
print("     The launch rebuilds the new slot from the master and starts it.")
print("  2. The other account on the old slot keeps running untouched.")
print("  3. Re-run check-fleet.py to confirm no shared slots remain.")
