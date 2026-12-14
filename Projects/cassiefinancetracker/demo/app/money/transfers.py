"""Flag money moving between the user's own accounts, so it isn't counted as income or spending.

Categories come from rules (money/rules.py), else from Plaid when it's highly confident, and both
outrank this module: a row a rule or Plaid's category has categorized is never pattern-flagged or
paired here. The user's own decisions outrank all of them.

Every flagged row records why (`transfer_source`):
  pattern  its description matched TRANSFER_PATTERNS
  pair     an opposite amount in another account within PAIR_WINDOW_DAYS
  user     the user ticked or unticked it; automatic flagging never touches it again
(A rule whose category is in the transfer group, such as Deposit, also sets 'pattern'.)
A pattern-flagged row can still pair, because often only one side of a transfer matches a
pattern (the card says "PAYMENT - THANK YOU", the checking side doesn't).

These functions don't commit; callers wrap them in `with conn:` so a failure rolls back with
the import or edit that triggered it.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from datetime import date, timedelta

TRANSFER_PATTERNS = ("ONLINE TRANSFER", "PAYMENT - THANK YOU", "EDWARD JONES")
PAIR_WINDOW_DAYS = 3

# A row can join a pair only if it isn't paired yet and neither the user, a rule nor Plaid's
# category has decided what it is (a category such as Investing or Rent says it isn't a move
# between accounts).
_PAIRABLE = (
    "transfer_pair IS NULL"
    " AND COALESCE(transfer_source, '') != 'user'"
    " AND COALESCE(category_source, '') NOT IN ('user', 'rule', 'plaid')"
    " AND amount_cents != 0"
)


def flag_transfers(conn: sqlite3.Connection, batch_id: str) -> int:
    """Flag transfers among the rows of one import batch. Returns how many rows became flagged."""
    ids = [r[0] for r in conn.execute("SELECT id FROM transactions WHERE import_batch = ?", (batch_id,))]
    return flag_rows(conn, ids)


def fetch_rows(conn: sqlite3.Connection, columns: str, ids: Iterable[str]) -> list[sqlite3.Row]:
    """These transactions (the ones that still exist), each once, in the order of `ids`."""
    order = {i: n for n, i in enumerate(dict.fromkeys(ids))}
    keys, rows = list(order), []
    for start in range(0, len(keys), 500):  # well under SQLite's limit on ? parameters
        chunk = keys[start : start + 500]
        rows += conn.execute(
            f"SELECT {columns} FROM transactions WHERE id IN ({', '.join('?' * len(chunk))})", chunk
        ).fetchall()
    return sorted(rows, key=lambda r: order[r["id"]])


def flag_rows(conn: sqlite3.Connection, ids: Iterable[str]) -> int:
    """Run the pattern pass, then the pair pass, over these rows. Counts rows that go from 0 to 1."""
    rows = fetch_rows(
        conn, "id, date, raw_description, category, category_source, is_transfer, transfer_source", ids
    )
    rows.sort(key=lambda r: (r["date"], r["id"]))
    flagged = 0

    for row in rows:
        if (row["is_transfer"] or row["transfer_source"] is not None
                or row["category_source"] in ("user", "rule", "plaid")):
            continue
        desc = row["raw_description"].upper()
        if not any(p in desc for p in TRANSFER_PATTERNS):
            continue
        conn.execute("UPDATE transactions SET is_transfer = 1, transfer_source = 'pattern' WHERE id = ?", (row["id"],))
        flagged += 1

    window = timedelta(days=PAIR_WINDOW_DAYS)
    for row in rows:
        me = conn.execute(
            f"SELECT id, account_id, date, amount_cents, is_transfer FROM transactions WHERE id = ? AND {_PAIRABLE}",
            (row["id"],),
        ).fetchone()
        if me is None:
            continue
        day = date.fromisoformat(me["date"])
        partner = conn.execute(
            f"SELECT id, is_transfer FROM transactions WHERE {_PAIRABLE}"
            " AND id != ? AND account_id != ? AND amount_cents = ? AND date BETWEEN ? AND ?"
            " ORDER BY abs(julianday(date) - julianday(?)), date, id LIMIT 1",
            (me["id"], me["account_id"], -me["amount_cents"], (day - window).isoformat(),
             (day + window).isoformat(), me["date"]),
        ).fetchone()
        if partner is None:
            continue
        for this, other, was_flagged in ((me["id"], partner["id"], me["is_transfer"]),
                                         (partner["id"], me["id"], partner["is_transfer"])):
            conn.execute(
                "UPDATE transactions SET is_transfer = 1, transfer_pair = ?,"
                " transfer_source = COALESCE(transfer_source, 'pair') WHERE id = ?",
                (other, this),
            )
            flagged += 0 if was_flagged else 1
    return flagged


def release_partners(conn: sqlite3.Connection, ids: Iterable[str]) -> list[str]:
    """Detach the pair partners of these rows (rows about to be deleted or unticked).

    A partner flagged only by pairing loses its flag; one that also matched a pattern stays
    flagged. Either way it's free to pair again. Returns the released partners' ids, for the
    caller to re-pair with `flag_rows` once the change is made.
    """
    ids = set(ids)
    released = []
    for i in ids:
        row = conn.execute("SELECT transfer_pair FROM transactions WHERE id = ?", (i,)).fetchone()
        partner = row["transfer_pair"] if row else None
        if partner is None or partner in ids:
            continue
        conn.execute(
            "UPDATE transactions SET transfer_pair = NULL,"
            " is_transfer = CASE WHEN transfer_source = 'pair' THEN 0 ELSE is_transfer END,"
            " transfer_source = CASE WHEN transfer_source = 'pair' THEN NULL ELSE transfer_source END"
            " WHERE id = ? AND transfer_pair = ?",
            (partner, i),
        )
        released.append(partner)
    return released
