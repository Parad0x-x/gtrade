import sqlite3
from datetime import UTC, datetime

from .feeds import DAY


class Book(sqlite3.Connection):
    # Consent belongs to this open connection only, never to the file on disk.
    live_confirmed = False


def connect(path):
    db = sqlite3.connect(path, timeout=30, factory=Book)
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS kills (
            ts INTEGER, mode TEXT, seat TEXT, reason TEXT, detail TEXT
        );
        CREATE INDEX IF NOT EXISTS kills_by_time ON kills(mode, ts);
        CREATE TABLE IF NOT EXISTS snapshots (
            ts INTEGER, mode TEXT, holdings TEXT, book REAL, dd REAL, vol REAL,
            hedge_pnl REAL, poll_s INTEGER
        );
        CREATE INDEX IF NOT EXISTS by_time ON snapshots(mode, ts);
        CREATE TABLE IF NOT EXISTS proposals (
            id INTEGER PRIMARY KEY, ts INTEGER, mode TEXT, action TEXT, reason TEXT,
            instrument TEXT, market TEXT, quantities TEXT, prices TEXT,
            message TEXT, realized REAL, slot TEXT, parent INTEGER
        );
        CREATE TABLE IF NOT EXISTS calls (
            ts INTEGER, action TEXT, hedge_pct REAL, reason TEXT, signal TEXT, error TEXT, picks TEXT
        );
        CREATE TABLE IF NOT EXISTS scans (ts INTEGER, result TEXT);
        CREATE TABLE IF NOT EXISTS coach (
            day INTEGER PRIMARY KEY, ts INTEGER, holdings TEXT, situation TEXT, book REAL, hedge_pnl REAL, want INTEGER
        );
        CREATE UNIQUE INDEX IF NOT EXISTS one_slot ON proposals(mode) WHERE slot IS NOT NULL;
    """)
    try:
        # Per-coin prices, values and betas for the app; older dbs gain the column here.
        db.execute("ALTER TABLE snapshots ADD COLUMN detail TEXT")
    except sqlite3.OperationalError:
        pass
    return db


def kill(db, now, mode, seat, reason, detail=""):
    db.execute("INSERT INTO kills VALUES (?,?,?,?,?)", (now, mode, seat, reason, detail))
    print(f"{mode} · {seat} STOP: {reason}" + (f" ({detail})" if detail else ""))


def paper_coverage(db, now):
    """Seconds of unbroken PAPER polling: 72 hours if that was ever reached, otherwise the current run."""
    # Count elapsed coverage, not calendar labels or repeated runs on a single day.
    start = previous = None
    for row in db.execute("""
        SELECT ts, poll_s FROM snapshots AS s WHERE mode='PAPER' AND ts<=?
        AND NOT EXISTS (
            SELECT 1 FROM kills AS k WHERE k.ts=s.ts AND k.mode=s.mode
            AND (k.reason='no data' OR k.seat='PUSH')
        ) ORDER BY ts
    """, (now,)):
        if previous is None or row["ts"] - previous > 2 * row["poll_s"] + 60:
            start = row["ts"]
        previous = row["ts"]
        if previous - start >= 3 * DAY:
            return 3 * DAY
    return previous - start if previous else 0


def paper_ready(db, now):
    return paper_coverage(db, now) >= 3 * DAY


def confirm_flat(db, proposal_id):
    with db:
        updated = db.execute("""
            UPDATE proposals SET slot=NULL WHERE id=? AND mode='LIVE' AND slot IS NOT NULL
        """, (proposal_id,))
        if not updated.rowcount:
            raise ValueError("No such reserved LIVE opening proposal")
        print(f"LIVE slot #{proposal_id} cleared by user. No order sent.")


def utc(ts):
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d %H:%M UTC")


def report(db, now):
    since = now - DAY
    print(f"gtrade | 24 hours ending {utc(now)}")
    print("Proposals:")
    for r in db.execute("SELECT * FROM proposals WHERE ts BETWEEN ? AND ? ORDER BY id", (since, now)):
        print(f"  #{r['id']} {utc(r['ts'])} {r['message']}")
    print("Kills by reason:")
    for r in db.execute("""
        SELECT mode, seat, reason, count(*) AS n FROM kills
        WHERE ts BETWEEN ? AND ? GROUP BY mode, seat, reason ORDER BY n DESC
    """, (since, now)):
        print(f"  {r['mode']} {r['seat']} {r['reason']}: {r['n']}")
    for r in db.execute("SELECT * FROM proposals WHERE slot IS NOT NULL"):
        print(f"{r['mode']} slot #{r['id']}: {r['slot']} {r['market']}")

    rows = db.execute("""
        SELECT * FROM snapshots WHERE mode='PAPER' AND ts BETWEEN ? AND ? ORDER BY ts, rowid
    """, (since, now)).fetchall()
    if not rows:
        print("No PAPER marks in this window.")
        return
    first, last = rows[0], rows[-1]
    equity = last["book"] + last["hedge_pnl"]
    print(f"PAPER at {utc(last['ts'])}: unhedged ${last['book']:,.2f}, hedged ${equity:,.2f}")
    if any(r["holdings"] != first["holdings"] for r in rows):
        print("PnL unavailable: holdings changed in this window.")
    else:
        spot = last["book"] - first["book"]
        hedged = spot + last["hedge_pnl"] - first["hedge_pnl"]
        print(f"PnL since {utc(first['ts'])}: unhedged ${spot:,.2f}, hedged ${hedged:,.2f}")
