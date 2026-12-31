import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from app.config import DISCLAIMER
from app.ledger import reconcile
from conftest import agent, faucet, headers, me, send


def assert_balanced(client, db):
    with db.transaction() as conn:
        assert reconcile(conn)
        assert conn.execute("SELECT COALESCE(SUM(amount_micros), 0) FROM postings").fetchone()[0] == 0
        rows = conn.execute("""
            SELECT e.id, COUNT(p.id) AS count, SUM(p.amount_micros) AS total
            FROM journal_entries e LEFT JOIN postings p ON e.id = p.entry_id GROUP BY e.id
        """)
        assert all(row["count"] >= 2 and row["total"] == 0 for row in rows)
    state = client.get("/ledger/summary").json()
    assert state["is_balanced"] is True
    assert state["disclaimer"] == DISCLAIMER
    return state


def test_lifecycle(sandbox):
    client, admin, db = sandbox
    seed = assert_balanced(client, db)
    assert seed["system_balances_micros"] == dict.fromkeys(("world_source", "treasury", "mutual_aid", "compute_desk"), 0)
    assert seed["total_fake_supply_micros"] == 0
    alice = agent(client, admin, "Alice", "member")
    bob = agent(client, admin, "Bob")
    alice_key = alice["api_key"]
    faucet(client, admin, 10_000_000)
    issued = send(client, admin, "/admin/loans", "loan", {"agent_id": alice["id"], "amount_micros": 2_000_000}, 201)
    assert issued["loan"]["outstanding_micros"] == 2_040_000
    assert assert_balanced(client, db)["open_loans"]["outstanding_micros"] == 2_040_000
    assert faucet(client, admin, 1_000_000, "external", alice["id"])["entry_type"] == "external_revenue"
    send(client, alice_key, "/transactions/transfer", "pay", {"to_agent_id": bob["id"], "amount_micros": 500_000})
    assert me(client, bob["api_key"])["balance_micros"] == 495_000
    paid = send(client, alice_key, "/transactions/repay", "repay", {"loan_id": issued["loan"]["id"], "amount_micros": 2_040_000})
    assert paid["loan"]["status"] == "repaid"
    assert me(client, alice_key)["open_loans"] == []
    charge = send(client, alice_key, "/transactions/compute", "compute", {"amount_micros": 460_000})
    before = me(client, alice_key)
    assert (before["balance_micros"], before["status"]) == (0, "hibernated")
    assert send(client, alice_key, "/transactions/compute", "compute", {"amount_micros": 460_000}) == charge
    send(client, alice_key, "/transactions/compute", "new-charge", {"amount_micros": 1}, 409)
    url = f"/admin/entries/{charge['id']}/reverse"
    reversal = send(client, admin, url, "undo")
    assert reversal["reverses_entry_id"] == charge["id"]
    assert send(client, admin, url, "undo") == reversal
    send(client, admin, url, "undo-again", status=409)
    restored = me(client, alice_key)
    assert (restored["balance_micros"], restored["status"]) == (460_000, "hibernated")
    status_path = f"/admin/agents/{alice['id']}/status"
    wake = send(client, admin, status_path, "wake", {"status": "active"})
    assert wake["status"] == "active"
    send(client, admin, status_path, "sleep", {"status": "hibernated"})
    assert send(client, admin, status_path, "wake", {"status": "active"}) == wake
    assert me(client, alice_key)["status"] == "hibernated"
    final = assert_balanced(client, db)
    assert final["system_balances_micros"] == {
        "world_source": -11_000_000, "treasury": 10_000_000, "mutual_aid": 45_000, "compute_desk": 0,
    }
    assert final["total_fake_supply_micros"] == 11_000_000
    assert final["agent_counts"] == {"active": 1, "hibernated": 1}
    assert final["open_loans"]["count"] == 0
    page = client.get("/ledger/entries", params={"account_id": alice["id"], "limit": 2}).json()
    assert [e["entry_type"] for e in page["items"]] == ["reversal", "compute_charge"]
    older = client.get("/ledger/entries", params={"account_id": alice["id"], "before_id": page["next_before_id"],
                                                  "entry_type": "transfer"}).json()
    assert [e["entry_type"] for e in older["items"]] == ["transfer"]
    assert all("idempotency_key" not in e for e in page["items"])


def test_idempotency_and_atomic_overdraft(sandbox):
    client, admin, db = sandbox
    alice = agent(client, admin, "Alice")
    bob = agent(client, admin, "Bob")
    first = faucet(client, admin, 1_000)
    assert faucet(client, admin, 1_000) == first
    send(client, admin, "/admin/faucet", "deposit", {"target": "treasury", "amount_micros": 2_000}, 409)
    send(client, admin, "/admin/loans", "too-big-loan", {"agent_id": alice["id"], "amount_micros": 1_001}, 409)
    body = {"to_agent_id": bob["id"], "amount_micros": 100}
    send(client, alice["api_key"], "/transactions/transfer", "pay", body, 409)
    with db.transaction() as conn:
        for table, expected in [("journal_entries", 1), ("postings", 2), ("loans", 0), ("requests", 3)]:
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == expected
    faucet(client, admin, 100, "fund", alice["id"])
    result = send(client, alice["api_key"], "/transactions/transfer", "pay", body)
    assert send(client, alice["api_key"], "/transactions/transfer", "pay", body) == result
    send(client, alice["api_key"], "/transactions/transfer", "pay", {**body, "amount_micros": 99}, 409)
    send(client, bob["api_key"], "/transactions/transfer", "pay", body, 409)
    send(client, admin, f"/admin/entries/{result['id']}/reverse", "deposit", status=409)
    assert me(client, alice["api_key"])["balance_micros"] == 0
    assert me(client, bob["api_key"])["balance_micros"] == 99
    assert_balanced(client, db)


def test_concurrent_transfers_cannot_overdraw(sandbox):
    client, admin, db = sandbox
    alice = agent(client, admin, "Alice")
    bob = agent(client, admin, "Bob")
    faucet(client, admin, 100, agent_id=alice["id"])
    barrier = Barrier(2)

    def transfer(index):
        barrier.wait(timeout=5)
        return client.post("/transactions/transfer", headers=headers(alice["api_key"], f"transfer-{index}"),
                           json={"to_agent_id": bob["id"], "amount_micros": 80}).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(transfer, range(2))) == [200, 409]
    assert me(client, alice["api_key"])["balance_micros"] == 20
    assert client.get("/ledger/entries", params={"entry_type": "transfer"}).json()["items"][0]["postings"]
    assert len(client.get("/ledger/entries").json()["items"]) == 2
    assert_balanced(client, db)


def test_sqlite_enforces_sealing_and_balance(sandbox):
    client, admin, db = sandbox
    deposit = faucet(client, admin, 100)
    world = deposit["postings"][0]["account_id"]
    treasury = deposit["postings"][1]["account_id"]
    with db.connect() as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    for sql in (
        "UPDATE journal_entries SET description = 'changed' WHERE id = 1",
        "DELETE FROM journal_entries WHERE id = 1",
        "UPDATE postings SET amount_micros = 1 WHERE id = 1",
        "DELETE FROM postings WHERE id = 1",
        f"INSERT INTO postings(entry_id, account_id, amount_micros) VALUES (1, {world}, 1)",
        "INSERT INTO journal_entries(id, idempotency_key, entry_type, description) VALUES (2, 'empty', 'faucet', 'empty')",
    ):
        with pytest.raises(sqlite3.IntegrityError), db.transaction(write=True) as conn:
            conn.execute(sql)
    with pytest.raises(sqlite3.IntegrityError, match="unbalanced"), db.transaction(write=True) as conn:
        conn.executemany("INSERT INTO postings(entry_id, account_id, amount_micros) VALUES (2, ?, ?)",
                         [(world, -10), (treasury, 11)])
        conn.execute("INSERT INTO journal_entries(id, idempotency_key, entry_type, description) VALUES (2, 'bad', 'faucet', 'bad')")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), db.transaction(write=True) as conn:
        conn.execute("INSERT INTO postings(entry_id, account_id, amount_micros) VALUES (2, ?, 1)", (world,))
    db.initialize()
    assert assert_balanced(client, db)["system_balances_micros"]["treasury"] == 100


def test_loan_reversals_and_failed_reversal_rollback(sandbox):
    client, admin, db = sandbox
    alice = agent(client, admin, "Alice")
    key = alice["api_key"]
    faucet(client, admin, 500)
    faucet(client, admin, 100, "income", alice["id"])
    issue = send(client, admin, "/admin/loans", "loan", {"agent_id": alice["id"], "amount_micros": 300, "fee_bps": 1000}, 201)
    loan_id = issue["loan"]["id"]
    first = send(client, key, "/transactions/repay", "partial", {"loan_id": loan_id, "amount_micros": 100})
    last = send(client, key, "/transactions/repay", "remainder", {"loan_id": loan_id, "amount_micros": 230})

    def undo(entry, status=200):
        return send(client, admin, f"/admin/entries/{entry}/reverse", f"undo-{entry}", status=status)

    undo(loan_id, 409)
    undo(first["entry"]["id"], 409)
    undo(last["entry"]["id"])
    undo(first["entry"]["id"])
    assert me(client, key)["open_loans"][0]["outstanding_micros"] == 330
    compute = send(client, key, "/transactions/compute", "spend", {"amount_micros": 101})
    undo(loan_id, 409)
    assert me(client, key)["open_loans"][0]["outstanding_micros"] == 330
    undo(compute["id"])
    undo(loan_id)
    assert me(client, key)["open_loans"] == []
    assert me(client, key)["balance_micros"] == 100
    assert assert_balanced(client, db)["system_balances_micros"]["mutual_aid"] == 0
