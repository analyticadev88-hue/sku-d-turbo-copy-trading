import sqlite3, pathlib, time, sys
from collections import Counter

DB = pathlib.Path(r"C:\skud\final\data\skud.sqlite3")
conn = sqlite3.connect(DB)
conn.row_factory = sqlite3.Row

now = time.time()

def heartbeat(login):
    return conn.execute(
        "SELECT connected, trading_allowed, margin_mode, last_seen, server "
        "FROM terminal_status WHERE login=?", (login,)
    ).fetchone()

def why(row):
    st = row["status"]
    if st == "placed":
        return f"PLACED ticket {row['ticket']}"
    if st == "rejected":
        return f"REJECTED by EA: {row['result_message'] or '(no message)'}"
    if st == "failed":
        return f"FAILED: {row['result_message'] or '(no message)'}"
    if st in ("queued", "claimed"):
        return f"PENDING ({st})"
    return st

print("=" * 100)
print("PER-MENTOR-TRADE REPORT  (every account, placed vs not)")
print("=" * 100)

# All mentor trades that produced at least one order
trades = conn.execute("""
  SELECT mentor_id, source_position_id, symbol, order_type, volume,
         MIN(created_at) AS first_at, COUNT(*) AS total_orders
  FROM orders
  WHERE mentor_id != '' AND source_position_id != ''
  GROUP BY mentor_id, source_position_id
  ORDER BY first_at DESC
""").fetchall()

print(f"\n{trades.__len__()} mentor trade(s) with orders.\n")

grand = Counter()
for t in trades:
    rows = conn.execute("""
      SELECT login, status, ticket, COALESCE(result_message,'') AS result_message
      FROM orders
      WHERE mentor_id=? AND source_position_id=?
      ORDER BY status, login
    """, (t["mentor_id"], t["source_position_id"])).fetchall()

    c = Counter(r["status"] for r in rows)
    grand.update(c)
    print("-" * 100)
    print(f"{t['symbol']} {t['order_type']} vol={t['volume']} "
          f"mentor_position={t['source_position_id']} mentor={t['mentor_id']} "
          f"orders={t['total_orders']}  ({dict(c)})")
    for r in rows:
        hb = heartbeat(r["login"])
        if hb:
            fresh = bool(hb["last_seen"]) and (now - hb["last_seen"] < 30)
            hb_txt = (f"hb={'OK' if (hb['connected'] and fresh) else 'STALE/OFF'}"
                      f" trade={'Y' if hb['trading_allowed'] else 'N'}"
                      f" mode={hb['margin_mode'] or '-'}"
                      f" srv={hb['server'] or '-'}")
        else:
            hb_txt = "hb=none"
        print(f"   {r['login']:<14} {why(r):<55} {hb_txt}")

print("\n" + "=" * 100)
print("FLEET SUMMARY (all mentor trades combined)")
print("=" * 100)
for status, n in grand.most_common():
    print(f"  {status:<10} {n}")

# Accounts that NEVER got an order from any mentor trade (asleep / netting / no mentor)
print("\n" + "=" * 100)
print("ACTIVE ACCOUNTS WITH ZERO ORDERS EVER (why no copies at all)")
print("=" * 100)
rows = conn.execute("""
  SELECT a.login, a.mentor_id, a.asleep, a.role,
         (SELECT COUNT(*) FROM orders o WHERE o.login = a.login) AS order_count,
         ts.connected, ts.trading_allowed, ts.margin_mode, ts.last_seen, ts.server
  FROM accounts a
  LEFT JOIN terminal_status ts ON ts.login = a.login
  WHERE a.is_active = 1
  ORDER BY a.login
""").fetchall()
zero = [r for r in rows if (r["order_count"] or 0) == 0]
for r in zero:
    reasons = []
    if r["asleep"]:
        reasons.append("asleep (zero-balance pause)")
    if not r["mentor_id"]:
        reasons.append("no mentor assigned")
    if (r["margin_mode"] or "") in ("netting", "exchange"):
        reasons.append(f"{r['margin_mode']} mode (copying requires hedging)")
    if r["last_seen"] is None:
        reasons.append("no heartbeat ever")
    else:
        fresh = now - r["last_seen"] < 30
        if not (r["connected"] and fresh):
            reasons.append(f"EA not connected (last seen {(now - r['last_seen']):.0f}s ago)")
    if not reasons:
        reasons.append("unknown — has mentor + connection but no order")
    print(f"  {r['login']:<14} mentor={r['mentor_id'] or '-':<12} {', '.join(reasons)}")

# Accounts that had SOME orders but never a placed one
print("\n" + "=" * 100)
print("ACCOUNTS THAT NEVER HAD A PLACED ORDER (but did get order attempts)")
print("=" * 100)
rows = conn.execute("""
  SELECT login,
         COUNT(*) AS total,
         SUM(status='placed') AS placed,
         SUM(status='failed') AS failed,
         SUM(status='rejected') AS rejected,
         SUM(status IN ('queued','claimed')) AS pending
  FROM orders
  GROUP BY login
  HAVING placed = 0
  ORDER BY total DESC
""").fetchall()
for r in rows:
    print(f"  {r['login']:<14} total={r['total']} failed={r['failed']} "
          f"rejected={r['rejected']} pending={r['pending']} placed=0")