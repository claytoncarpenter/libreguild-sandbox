import json
from collections import defaultdict
from collections.abc import Callable
from hashlib import sha256
from sqlite3 import Connection

from app.db import Database

ACCOUNT_COLUMNS = "id, name, kind, agent_class, status, credit_limit_micros, created_at"
ENTRY_COLUMNS = "id, entry_type, description, reverses_entry_id, created_at"


class LedgerError(Exception):
    def __init__(self, status: int, detail: str):
        self.status = status
        self.detail = detail


def mutate(db: Database, key: str, actor: str, operation: str, params: dict, work: Callable):
    fingerprint = sha256(json.dumps([actor, operation, params], sort_keys=True).encode()).hexdigest()
    with db.transaction(write=True) as conn:
        row = conn.execute("SELECT fingerprint, response_json FROM requests WHERE idempotency_key = ?", (key,)).fetchone()
        if row:
            if row["fingerprint"] != fingerprint:
                raise LedgerError(409, "Idempotency-Key already used for a different request")
            return json.loads(row["response_json"])
        result = work(conn)
        receipt = {field: value for field, value in result.items() if field != "api_key"}
        conn.execute("INSERT INTO requests VALUES (?, ?, ?)", (key, fingerprint, json.dumps(receipt)))
        return result


def account(conn: Connection, account_id: int, *, agent_only: bool = False):
    row = conn.execute(f"SELECT {ACCOUNT_COLUMNS} FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if row is None or (agent_only and row["kind"] != "agent"):
        raise LedgerError(404, "Account not found")
    return dict(row)


def system_ids(conn: Connection):
    return {row["name"]: row["id"] for row in conn.execute("SELECT id, name FROM accounts WHERE kind = 'system'")}


def balance(conn: Connection, account_id: int) -> int:
    # Python integers keep historical turnover from overflowing SQLite's SUM.
    return sum(row[0] for row in conn.execute("SELECT amount_micros FROM postings WHERE account_id = ?", (account_id,)))


def balances(conn: Connection):
    totals = defaultdict(int)
    for row in conn.execute("SELECT account_id, amount_micros FROM postings"):
        totals[row["account_id"]] += row["amount_micros"]
    return totals


def entry(conn: Connection, entry_id: int):
    row = conn.execute(f"SELECT {ENTRY_COLUMNS} FROM journal_entries WHERE id = ?", (entry_id,)).fetchone()
    if row is None:
        raise LedgerError(404, "Journal entry not found")
    return {**dict(row), "postings": [dict(posting) for posting in conn.execute(
        "SELECT id, entry_id, account_id, amount_micros FROM postings WHERE entry_id = ? ORDER BY id", (entry_id,)
    )]}


def post(conn: Connection, key: str, entry_type: str, description: str, postings: list[tuple[int, int]], *, reverses: int | None = None):
    """Post only inside the same immediate transaction used for business state and receipts."""
    lines = [(account_id, amount) for account_id, amount in postings if amount != 0]
    if len(lines) < 2 or len({account_id for account_id, _ in lines}) != len(lines) or sum(amount for _, amount in lines) != 0:
        raise ValueError("Postings must be balanced and use at least two distinct accounts")
    for account_id, delta in lines:
        row = conn.execute("SELECT allow_negative FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if row is None:
            raise LedgerError(404, "Account not found")
        if delta < 0 and not row["allow_negative"] and balance(conn, account_id) + delta < 0:
            raise LedgerError(409, "Insufficient funds")
    entry_id = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM journal_entries").fetchone()[0]
    conn.executemany("INSERT INTO postings(entry_id, account_id, amount_micros) VALUES (?, ?, ?)",
                     [(entry_id, account_id, amount) for account_id, amount in lines])
    conn.execute("INSERT INTO journal_entries(id, idempotency_key, entry_type, description, reverses_entry_id) VALUES (?, ?, ?, ?, ?)",
                 (entry_id, key, entry_type, description, reverses))
    return entry(conn, entry_id)


def reconcile(conn: Connection) -> bool:
    bad_entry = conn.execute("""
        SELECT e.id FROM journal_entries AS e LEFT JOIN postings AS p ON p.entry_id = e.id
        GROUP BY e.id HAVING COUNT(p.id) < 2 OR SUM(p.amount_micros) <> 0 LIMIT 1
    """).fetchone()
    total = sum(row[0] for row in conn.execute("SELECT amount_micros FROM postings"))
    return bad_entry is None and total == 0


def loan(conn: Connection, loan_id: int, *, agent_id: int | None = None):
    row = conn.execute("SELECT * FROM loans WHERE id = ?", (loan_id,)).fetchone()
    if row is None or (agent_id is not None and row["agent_id"] != agent_id):
        raise LedgerError(404, "Loan not found")
    return dict(row)


def fee(amount: int, bps: int) -> int:
    return amount * bps // 10_000


def set_outstanding(conn: Connection, loan_id: int, outstanding: int):
    conn.execute("UPDATE loans SET outstanding_micros = ?, status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                 (outstanding, "open" if outstanding else "repaid", loan_id))


def reverse(conn: Connection, key: str, entry_id: int):
    original = entry(conn, entry_id)
    if original["entry_type"] == "reversal":
        raise LedgerError(409, "Reversal entries cannot be reversed")
    if conn.execute("SELECT 1 FROM journal_entries WHERE reverses_entry_id = ?", (entry_id,)).fetchone():
        raise LedgerError(409, "Entry already reversed")
    if original["entry_type"] in {"loan_disbursement", "loan_repayment"}:
        repayment = conn.execute("SELECT * FROM loan_repayments WHERE entry_id = ?", (entry_id,)).fetchone()
        loan_id = repayment["loan_id"] if repayment else entry_id
        current = loan(conn, loan_id)
        newest = conn.execute("""
            SELECT MAX(r.entry_id) FROM loan_repayments AS r
            WHERE r.loan_id = ? AND NOT EXISTS (
                SELECT 1 FROM journal_entries WHERE reverses_entry_id = r.entry_id
            )
        """, (loan_id,)).fetchone()[0]
        if newest is not None and newest != entry_id:
            raise LedgerError(409, "Reverse newer loan repayments first")
        set_outstanding(conn, loan_id, current["outstanding_micros"] + repayment["amount_micros"] if repayment else 0)
    return post(conn, key, "reversal", f"Reversal of entry {entry_id}",
                [(p["account_id"], -p["amount_micros"]) for p in original["postings"]], reverses=entry_id)
