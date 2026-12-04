# Fleet health checks: dark-account breakdown, shared-slot hazard, ghost order
# lookup. Read-only against the live database (safe while the bridge runs).
#
# Run on the server:
#   python C:\skud\final\check-fleet.py
import sqlite3
import time
from pathlib import Path

DB = Path(r"C:\skud\final\data\skud.sqlite3")
conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
conn.row_factory = sqlite3.Row
now = time.time()

print("=" * 90)
print("1. DARK-ACCOUNT BREAKDOWN (active, not paused)")
print("=" * 90)
rows = conn.execute(
    "SELECT a.login, a.updated_at, a.folder_path, ts.last_seen, ts.connected, ts.margin_mode, ts.balance "
    "FROM accounts a LEFT JOIN terminal_status ts ON ts.login = a.login "
    "WHERE a.is_active = 1 AND a.asleep = 0 ORDER BY a.login"
).fetchall()
never, stale, live = [], [], []
for row in rows:
    last_seen = row["last_seen"]
    if last_seen is None:
        never.append(row)
    elif now - last_seen < 120:
        live.append(row)
    else:
        stale.append(row)

print(f"\nLIVE (heartbeat under 2 min old): {len(live)}")
for r in live:
    mode = r["margin_mode"] or "EMPTY - old EA still running, recompile/refresh needed"
    print(f"  {r['login']:<14} mode={mode:<12} balance={r['balance']}")

print(f"\nSTALE heartbeat (over 2 min old): {len(stale)}")
for r in stale:
    age = (now - r["last_seen"]) / 3600
    print(f"  {r['login']:<14} last seen {age:.1f}h ago   slot={r['folder_path']}")

print(f"\nNEVER reported: {len(never)}  -> EA never posted (not necessarily credentials)")
for r in never:
    print(f"  {r['login']:<14} slot={r['folder_path']}")

print()
print("=" * 90)
print("2. SHARED SLOT CHECK (must be empty)")
print("=" * 90)
shared = conn.execute(
    "SELECT folder_path, COUNT(*) AS c, GROUP_CONCAT(login) AS logins "
    "FROM accounts WHERE is_active = 1 GROUP BY folder_path HAVING c > 1"
).fetchall()
if shared:
    for r in shared:
        print(f"  PROBLEM: {r['folder_path']} shared by {r['c']} accounts: {r['logins']}")
else:
    print("  OK - no shared slots.")

print()
print("=" * 90)
print("3. GHOST ORDER LOOKUP (the 404 ack)")
print("=" * 90)
order = conn.execute(
    "SELECT id, login, status, result_message FROM orders WHERE id = ?",
    ("f5312a82-3b84-4bcb-8901-0afc82717113",),
).fetchone()
if order:
    print(f"  Found: login={order['login']} status={order['status']} message={order['result_message']}")
else:
    print("  Order f5312a82-... is NOT in this database -> ghost retry from an old DB.")
    print("  The 8.12 EA discards these automatically on the 404, so it stops on its own.")

print()
print("=" * 90)
print("4. NON-EXPIRY FAILURES (last 24h) - possible untracked live positions")
print("=" * 90)
failed = conn.execute(
    "SELECT login, symbol, order_type, status, result_message, source_position_id "
    "FROM orders WHERE status='failed' AND result_message NOT LIKE 'Order expired%' "
    "AND created_at > ? ORDER BY created_at DESC",
    (now - 86400,),
).fetchall()
if failed:
    for r in failed:
        print(f"  {r['login']:<14} {r['order_type']:<12} {r['symbol']:<28} {r['result_message']}")
    print()
    print("  For each: check that login's MT5 for an open position matching the trade.")
    print("  A 'Terminal stopped before reporting' row can hide a real fill the bridge")
    print("  never recorded - the mentor's close will not reach it.")
else:
    print("  None - every failure in the last 24h was a stale-order expiry.")

conn.close()
