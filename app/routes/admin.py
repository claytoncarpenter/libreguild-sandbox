import secrets
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request, Response

from app import ledger
from app.auth import DB, IdempotencyKey, key_hash, require_admin
from app.schemas import ChangeStatus, CreateAgent, Faucet, IssueLoan

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])
PathID = Annotated[int, Path(gt=0, le=2**63 - 1)]


@router.post("/agents", status_code=201)
def create_agent(body: CreateAgent, key: IdempotencyKey, db: DB, response: Response):
    response.headers["Cache-Control"] = "no-store"

    def work(conn):
        api_key = secrets.token_urlsafe(32)
        cursor = conn.execute("""
            INSERT INTO accounts(name, kind, agent_class, credit_limit_micros, api_key_hash)
            VALUES (?, 'agent', ?, ?, ?)
        """, (body.name, body.agent_class, body.credit_limit_micros, key_hash(api_key)))
        return {**ledger.account(conn, cursor.lastrowid), "balance_micros": 0, "api_key": api_key}

    return ledger.mutate(db, key, "admin", "create_agent", body.model_dump(), work)


@router.post("/agents/{agent_id}/status")
def change_status(agent_id: PathID, body: ChangeStatus, key: IdempotencyKey, db: DB):
    def work(conn):
        ledger.account(conn, agent_id, agent_only=True)
        conn.execute("UPDATE accounts SET status = ? WHERE id = ?", (body.status, agent_id))
        return ledger.account(conn, agent_id)

    return ledger.mutate(db, key, "admin", "change_status", {"agent_id": agent_id, **body.model_dump()}, work)


@router.post("/faucet")
def faucet(body: Faucet, key: IdempotencyKey, db: DB):
    def work(conn):
        systems = ledger.system_ids(conn)
        if body.agent_id is not None:
            target = ledger.account(conn, body.agent_id, agent_only=True)["id"]
            kind, description = "external_revenue", "Simulated external customer payment"
        else:
            target = systems["treasury"]
            kind, description = "faucet", "Simulated deposit into treasury"
        return ledger.post(conn, key, kind, description,
                           [(systems["world_source"], -body.amount_micros), (target, body.amount_micros)])

    return ledger.mutate(db, key, "admin", "faucet", body.model_dump(), work)


@router.post("/loans", status_code=201)
def issue_loan(body: IssueLoan, key: IdempotencyKey, db: DB, request: Request):
    def work(conn):
        ledger.account(conn, body.agent_id, agent_only=True)
        treasury = ledger.system_ids(conn)["treasury"]
        amount = body.amount_micros
        bps = request.app.state.settings.loan_fee_bps if body.fee_bps is None else body.fee_bps
        journal = ledger.post(conn, key, "loan_disbursement", "Guild loan disbursement",
                              [(treasury, -amount), (body.agent_id, amount)])
        conn.execute("""
            INSERT INTO loans(id, agent_id, principal_micros, fee_bps, outstanding_micros, status)
            VALUES (?, ?, ?, ?, ?, 'open')
        """, (journal["id"], body.agent_id, amount, bps, amount + ledger.fee(amount, bps)))
        return {"entry": journal, "loan": ledger.loan(conn, journal["id"])}

    return ledger.mutate(db, key, "admin", "issue_loan", body.model_dump(), work)


@router.post("/entries/{entry_id}/reverse")
def reverse_entry(entry_id: PathID, key: IdempotencyKey, db: DB):
    return ledger.mutate(db, key, "admin", "reverse", {"entry_id": entry_id},
                         lambda conn: ledger.reverse(conn, key, entry_id))
