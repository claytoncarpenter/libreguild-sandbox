from typing import Annotated

from fastapi import APIRouter, Query

from app import ledger
from app.auth import DB
from app.config import DISCLAIMER
from app.schemas import EntryType

router = APIRouter(tags=["public"])
Limit = Annotated[int, Query(ge=1, le=100)]
Cursor = Annotated[int | None, Query(gt=0, le=2**63 - 1)]


@router.get("/health")
def health(db: DB):
    with db.connect() as conn:
        conn.execute("SELECT 1 FROM accounts LIMIT 1").fetchone()
    return {"status": "ok"}


@router.get("/ledger/summary")
def summary(db: DB):
    with db.transaction() as conn:
        totals = ledger.balances(conn)
        systems = {name: totals[account_id] for name, account_id in ledger.system_ids(conn).items()}
        agents = {"active": 0, "hibernated": 0}
        for row in conn.execute("SELECT status, COUNT(*) AS count FROM accounts WHERE kind = 'agent' GROUP BY status"):
            agents[row["status"]] = row["count"]
        open_count = open_outstanding = open_principal = 0
        for row in conn.execute("SELECT principal_micros, outstanding_micros FROM loans WHERE status = 'open'"):
            open_count += 1
            open_outstanding += row["outstanding_micros"]
            open_principal += row["principal_micros"]
        return {
            "disclaimer": DISCLAIMER,
            "total_fake_supply_micros": -systems["world_source"],
            "system_balances_micros": systems,
            "agent_counts": agents,
            "open_loans": {"count": open_count, "principal_micros": open_principal, "outstanding_micros": open_outstanding},
            "is_balanced": ledger.reconcile(conn),
        }


@router.get("/ledger/entries")
def entries(db: DB, account_id: Cursor = None, entry_type: EntryType | None = None,
            before_id: Cursor = None, limit: Limit = 50):
    clauses, values = ["1 = 1"], []
    if account_id is not None:
        clauses.append("EXISTS (SELECT 1 FROM postings p WHERE p.entry_id = e.id AND p.account_id = ?)")
        values.append(account_id)
    if entry_type is not None:
        clauses.append("e.entry_type = ?")
        values.append(entry_type)
    if before_id is not None:
        clauses.append("e.id < ?")
        values.append(before_id)
    with db.transaction() as conn:
        ids = [row[0] for row in conn.execute(
            f"SELECT e.id FROM journal_entries e WHERE {' AND '.join(clauses)} ORDER BY e.id DESC LIMIT ?",
            (*values, limit + 1),
        )]
        return {"items": [ledger.entry(conn, entry_id) for entry_id in ids[:limit]],
                "next_before_id": ids[limit - 1] if len(ids) > limit else None}


@router.get("/agents")
def agents(db: DB, before_id: Cursor = None, limit: Limit = 50):
    with db.transaction() as conn:
        rows = conn.execute("""
            SELECT id, name, agent_class, status FROM accounts WHERE kind = 'agent' AND (? IS NULL OR id < ?)
            ORDER BY id DESC LIMIT ?
        """, (before_id, before_id, limit + 1)).fetchall()
        return {"items": [{**dict(row), "balance_micros": ledger.balance(conn, row["id"])} for row in rows[:limit]],
                "next_before_id": rows[limit - 1]["id"] if len(rows) > limit else None}
