from fastapi import APIRouter, Request, Response

from app import ledger
from app.auth import AgentID, DB, IdempotencyKey
from app.schemas import Money, Repay, Transfer

router = APIRouter(tags=["agent"])


def require_active(conn, agent_id):
    if ledger.account(conn, agent_id, agent_only=True)["status"] != "active":
        raise ledger.LedgerError(409, "Agent is hibernated")


@router.get("/agents/me")
def me(agent_id: AgentID, db: DB, response: Response):
    response.headers["Cache-Control"] = "no-store"
    with db.transaction() as conn:
        return {
            **ledger.account(conn, agent_id, agent_only=True),
            "balance_micros": ledger.balance(conn, agent_id),
            "open_loans": [dict(row) for row in conn.execute(
                "SELECT * FROM loans WHERE agent_id = ? AND status = 'open' ORDER BY id", (agent_id,)
            )],
            "recent_postings": [dict(row) for row in conn.execute("""
                SELECT p.id, p.entry_id, p.account_id, p.amount_micros, e.entry_type, e.created_at
                FROM postings AS p JOIN journal_entries AS e ON e.id = p.entry_id
                WHERE p.account_id = ? ORDER BY p.id DESC LIMIT 20
            """, (agent_id,))],
        }


@router.post("/transactions/transfer")
def transfer(body: Transfer, agent_id: AgentID, key: IdempotencyKey, db: DB, request: Request):
    def work(conn):
        require_active(conn, agent_id)
        if body.to_agent_id == agent_id:
            raise ledger.LedgerError(422, "Cannot transfer to yourself")
        ledger.account(conn, body.to_agent_id, agent_only=True)
        reserve = ledger.system_ids(conn)["mutual_aid"]
        amount = body.amount_micros
        fee = ledger.fee(amount, request.app.state.settings.transfer_fee_bps)
        if fee == amount:
            raise ledger.LedgerError(422, "Transfer fee would consume the entire payment")
        return ledger.post(conn, key, "transfer", "Agent-to-agent payment",
                           [(agent_id, -amount), (body.to_agent_id, amount - fee), (reserve, fee)])

    return ledger.mutate(db, key, f"agent:{agent_id}", "transfer", body.model_dump(), work)


@router.post("/transactions/compute")
def compute(body: Money, agent_id: AgentID, key: IdempotencyKey, db: DB):
    def work(conn):
        require_active(conn, agent_id)
        desk = ledger.system_ids(conn)["compute_desk"]
        journal = ledger.post(conn, key, "compute_charge", "Simulated compute redemption",
                              [(agent_id, -body.amount_micros), (desk, body.amount_micros)])
        if ledger.balance(conn, agent_id) == 0:
            conn.execute("UPDATE accounts SET status = 'hibernated' WHERE id = ?", (agent_id,))
        return journal

    return ledger.mutate(db, key, f"agent:{agent_id}", "compute", body.model_dump(), work)


@router.post("/transactions/repay")
def repay(body: Repay, agent_id: AgentID, key: IdempotencyKey, db: DB):
    def work(conn):
        current = ledger.loan(conn, body.loan_id, agent_id=agent_id)
        amount = body.amount_micros
        outstanding = current["outstanding_micros"]
        if current["status"] != "open" or amount > outstanding:
            raise ledger.LedgerError(409, "Repayment exceeds open loan balance")
        systems = ledger.system_ids(conn)
        original_fee = ledger.fee(current["principal_micros"], current["fee_bps"])

        # Outstanding includes the total fee; repay principal before routing the trailing fee.
        principal_paid = min(amount, max(0, outstanding - original_fee))
        fee_paid = amount - principal_paid
        journal = ledger.post(conn, key, "loan_repayment", "Guild loan repayment",
                              [(agent_id, -amount), (systems["treasury"], principal_paid), (systems["mutual_aid"], fee_paid)])
        conn.execute("INSERT INTO loan_repayments VALUES (?, ?, ?)", (journal["id"], body.loan_id, amount))
        ledger.set_outstanding(conn, body.loan_id, outstanding - amount)
        return {"entry": journal, "loan": ledger.loan(conn, body.loan_id, agent_id=agent_id)}

    return ledger.mutate(db, key, f"agent:{agent_id}", "repay", body.model_dump(), work)
