import secrets
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request, Response

from app import identity, ledger
from app.auth import DB, IdempotencyKey, key_hash, require_admin
from app.config import DISCLAIMER
from app.schemas import ChangeStatus, CreateAgent, Faucet, IssueLoan

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])
PathID = Annotated[int, Path(gt=0, le=2**63 - 1)]


@router.get("/overview")
def overview(db: DB, request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    settings = request.app.state.settings
    with db.transaction() as conn:
        totals = ledger.balances(conn)
        sys_rows = conn.execute("SELECT id, name FROM accounts WHERE kind = 'system' ORDER BY id").fetchall()
        systems = {row["name"]: totals[row["id"]] for row in sys_rows}
        system_accounts = [{"id": row["id"], "name": row["name"], "balance_micros": totals[row["id"]]} for row in sys_rows]

        posting_counts = {
            row["account_id"]: row["cnt"]
            for row in conn.execute("SELECT account_id, COUNT(*) AS cnt FROM postings GROUP BY account_id")
        }
        loan_counts = {
            row["agent_id"]: row["cnt"]
            for row in conn.execute("SELECT agent_id, COUNT(*) AS cnt FROM loans GROUP BY agent_id")
        }
        id_counts = {
            row["account_id"]: row["cnt"]
            for row in conn.execute(
                "SELECT account_id, COUNT(*) AS cnt FROM identities WHERE account_id IS NOT NULL GROUP BY account_id"
            )
        }
        br_counts = {
            row["account_id"]: row["cnt"]
            for row in conn.execute(
                "SELECT account_id, COUNT(*) AS cnt FROM identity_branches WHERE account_id IS NOT NULL GROUP BY account_id"
            )
        }

        agent_rows = conn.execute(
            f"SELECT {ledger.ACCOUNT_COLUMNS} FROM accounts WHERE kind = 'agent' ORDER BY id DESC"
        ).fetchall()
        agent_counts = {"active": 0, "hibernated": 0}
        agents = []
        for row in agent_rows:
            agent_counts[row["status"]] = agent_counts.get(row["status"], 0) + 1
            pc = posting_counts.get(row["id"], 0)
            lc = loan_counts.get(row["id"], 0)
            ic = id_counts.get(row["id"], 0) + br_counts.get(row["id"], 0)
            agents.append(
                {
                    **dict(row),
                    "balance_micros": totals[row["id"]],
                    "posting_count": pc,
                    "loan_count": lc,
                    "identity_count": ic,
                    "can_delete": pc == 0 and lc == 0 and ic == 0,
                }
            )

        loans = [dict(row) for row in conn.execute("SELECT * FROM loans ORDER BY id DESC LIMIT 200")]
        open_loans = {
            "count": sum(1 for ln in loans if ln["status"] == "open"),
            "principal_micros": sum(ln["principal_micros"] for ln in loans if ln["status"] == "open"),
            "outstanding_micros": sum(ln["outstanding_micros"] for ln in loans if ln["status"] == "open"),
        }

        reversed_by = {
            row["reverses_entry_id"]: row["id"]
            for row in conn.execute(
                "SELECT id, reverses_entry_id FROM journal_entries WHERE reverses_entry_id IS NOT NULL"
            )
        }
        entry_ids = [
            row[0] for row in conn.execute("SELECT id FROM journal_entries ORDER BY id DESC LIMIT 100")
        ]
        entries = [
            {**ledger.entry(conn, eid), "reversed_by_entry_id": reversed_by.get(eid)}
            for eid in entry_ids
        ]

        ident_rows = conn.execute("SELECT * FROM identities ORDER BY id DESC").fetchall()
        identities = []
        for row in ident_rows:
            branches = conn.execute(
                "SELECT id, parent_checkpoint_id FROM identity_branches WHERE identity_id = ? ORDER BY id",
                (row["id"],),
            ).fetchall()
            cp_count = conn.execute(
                "SELECT COUNT(*) FROM identity_checkpoints WHERE identity_id = ?", (row["id"],)
            ).fetchone()[0]
            all_valid = all(identity.verify_branch_chain(conn, br["id"]) for br in branches)
            identities.append(
                {
                    "id": row["id"],
                    "name": row["name"],
                    "account_id": row["account_id"],
                    "model": {"kind": row["model_kind"], "value": row["model_value"]},
                    "genesis_checkpoint_id": row["genesis_checkpoint_id"],
                    "branch_count": len(branches),
                    "checkpoint_count": cp_count,
                    "chain_valid": all_valid,
                    "created_at": row["created_at"],
                }
            )

        return {
            "disclaimer": DISCLAIMER,
            "total_fake_supply_micros": -systems.get("world_source", 0),
            "system_balances_micros": systems,
            "system_accounts": system_accounts,
            "agent_counts": agent_counts,
            "open_loans": open_loans,
            "is_balanced": ledger.reconcile(conn),
            "defaults": {
                "transfer_fee_bps": settings.transfer_fee_bps,
                "loan_fee_bps": settings.loan_fee_bps,
                "identity_same_threshold": settings.identity_same_threshold,
                "identity_descendant_threshold": settings.identity_descendant_threshold,
                "identity_challenge_size": settings.identity_challenge_size,
            },
            "agents": agents,
            "loans": loans,
            "entries": entries,
            "identities": identities,
        }


@router.delete("/agents/{agent_id}")
def delete_agent(agent_id: PathID, db: DB):
    with db.transaction(write=True) as conn:
        ledger.account(conn, agent_id, agent_only=True)
        has_postings = conn.execute("SELECT 1 FROM postings WHERE account_id = ? LIMIT 1", (agent_id,)).fetchone()
        has_loans = conn.execute("SELECT 1 FROM loans WHERE agent_id = ? LIMIT 1", (agent_id,)).fetchone()
        has_identity = conn.execute(
            """
            SELECT 1 FROM identities WHERE account_id = ?
            UNION ALL
            SELECT 1 FROM identity_branches WHERE account_id = ?
            LIMIT 1
            """,
            (agent_id, agent_id),
        ).fetchone()
        if has_postings or has_loans or has_identity:
            raise ledger.LedgerError(
                409,
                "Cannot delete an agent with ledger postings, loans, or bound identities; hibernate it instead",
            )
        conn.execute("DELETE FROM accounts WHERE id = ? AND kind = 'agent'", (agent_id,))
        return {"deleted": True, "agent_id": agent_id}


def _delete_branch_rows(conn, branch_id: int) -> int:
    cp_ids = [
        row["id"]
        for row in conn.execute("SELECT id FROM identity_checkpoints WHERE branch_id = ?", (branch_id,))
    ]
    if cp_ids:
        placeholders = ",".join("?" for _ in cp_ids)
        conn.execute(f"DELETE FROM identity_challenges WHERE checkpoint_id IN ({placeholders})", cp_ids)
        conn.execute(f"DELETE FROM identity_commitments WHERE checkpoint_id IN ({placeholders})", cp_ids)
        conn.execute(f"DELETE FROM identity_checkpoints WHERE branch_id = ?", (branch_id,))
    conn.execute("DELETE FROM identity_branches WHERE id = ?", (branch_id,))
    return len(cp_ids)


@router.delete("/identity-branches/{branch_id}")
def delete_identity_branch(branch_id: PathID, db: DB):
    with db.transaction(write=True) as conn:
        branch = conn.execute("SELECT * FROM identity_branches WHERE id = ?", (branch_id,)).fetchone()
        if branch is None:
            raise ledger.LedgerError(404, "Branch not found")
        if branch["parent_checkpoint_id"] is None:
            raise ledger.LedgerError(409, "Cannot delete the root branch directly; delete the identity instead")
        child_fork = conn.execute(
            """
            SELECT b.id FROM identity_branches b
            JOIN identity_checkpoints c ON c.id = b.parent_checkpoint_id
            WHERE c.branch_id = ?
            LIMIT 1
            """,
            (branch_id,),
        ).fetchone()
        if child_fork is not None:
            raise ledger.LedgerError(409, "Delete child forked branches before deleting this branch")
        removed = _delete_branch_rows(conn, branch_id)
        return {"deleted": True, "branch_id": branch_id, "deleted_checkpoints": removed}


@router.delete("/identities/{identity_id}")
def delete_identity(identity_id: PathID, db: DB):
    with db.transaction(write=True) as conn:
        ident = conn.execute("SELECT id FROM identities WHERE id = ?", (identity_id,)).fetchone()
        if ident is None:
            raise ledger.LedgerError(404, "Identity not found")
        branch_ids = [
            row["id"]
            for row in conn.execute("SELECT id FROM identity_branches WHERE identity_id = ? ORDER BY id DESC", (identity_id,))
        ]
        removed_cps = 0
        # Delete in reverse creation order to unwind forks cleanly.
        for bid in branch_ids:
            removed_cps += _delete_branch_rows(conn, bid)
        conn.execute("DELETE FROM identities WHERE id = ?", (identity_id,))
        return {
            "deleted": True,
            "identity_id": identity_id,
            "deleted_branches": len(branch_ids),
            "deleted_checkpoints": removed_cps,
        }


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
