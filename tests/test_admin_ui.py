from conftest import agent, faucet, headers, send


def test_index_home_page(sandbox):
    client, admin, _ = sandbox
    resp = client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert "content-security-policy" in resp.headers
    assert "/admin-ui" in resp.text
    assert "/docs" in resp.text
    assert "SANDBOX ONLY" in resp.text
    assert admin not in resp.text


def test_admin_ui_served_with_security_headers(sandbox):
    client, admin, _ = sandbox
    resp = client.get("/admin-ui")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-frame-options"] == "DENY"
    assert "content-security-policy" in resp.headers
    assert admin not in resp.text
    assert "Libre Guild Sandbox" in resp.text


def test_admin_overview_and_auth(sandbox):
    client, admin, _ = sandbox
    alice = agent(client, admin, "Alice")
    assert client.get("/admin/overview").status_code == 401
    assert client.get("/admin/overview", headers=headers("wrong")).status_code == 401
    assert client.get("/admin/overview", headers=headers(alice["api_key"])).status_code == 401

    resp = client.get("/admin/overview", headers=headers(admin))
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    data = resp.json()
    assert data["is_balanced"] is True
    assert len(data["system_accounts"]) == 4
    assert data["agents"][0]["id"] == alice["id"]
    assert data["agents"][0]["can_delete"] is True
    assert "api_key_hash" not in resp.text
    assert alice["api_key"] not in resp.text


def test_delete_agent_respects_ledger_integrity(sandbox):
    client, admin, _ = sandbox
    unused = agent(client, admin, "Unused")
    funded = agent(client, admin, "Funded")
    faucet(client, admin, 1_000, "fund-alice", funded["id"])

    # Auth required.
    assert client.delete(f"/admin/agents/{unused['id']}").status_code == 401
    assert client.delete(f"/admin/agents/{unused['id']}", headers=headers(funded["api_key"])).status_code == 401

    # Unused agent can be deleted.
    res = client.delete(f"/admin/agents/{unused['id']}", headers=headers(admin))
    assert res.status_code == 200 and res.json() == {"deleted": True, "agent_id": unused["id"]}
    assert client.delete(f"/admin/agents/{unused['id']}", headers=headers(admin)).status_code == 404

    # Funded agent with postings cannot be deleted.
    blocked = client.delete(f"/admin/agents/{funded['id']}", headers=headers(admin))
    assert blocked.status_code == 409
    assert client.get("/ledger/summary").json()["is_balanced"] is True


def test_delete_identity_and_branches_cascade_cleanly(sandbox):
    client, admin, db = sandbox
    alice = agent(client, admin, "Alice")
    chunks = [
        f"memory line number {i} contains alpha beta gamma delta epsilon zeta recorded on 2026-01-{(i % 28) + 1:02d}"
        for i in range(10)
    ]
    model = {"kind": "closed", "value": "example/model/v1"}
    cp0 = send(client, alice["api_key"], "/identity/checkpoint", "id-del-0", {"name": "DelTest", "chunks": chunks, "model": model}, 201)
    # Bound identity blocks deleting the agent too.
    assert client.delete(f"/admin/agents/{alice['id']}", headers=headers(admin)).status_code == 409

    fork = send(client, alice["api_key"], "/identity/fork", "id-del-fork", {"parent_checkpoint_id": cp0["checkpoint_id"], "name": "copy-2"}, 201)
    send(client, alice["api_key"], "/identity/checkpoint", "id-del-fork-cp", {"branch_id": fork["branch_id"], "chunks": chunks, "model": model}, 201)

    # Cannot delete root branch directly.
    assert client.delete(f"/admin/identity-branches/{cp0['branch_id']}", headers=headers(admin)).status_code == 409

    # Can delete forked branch cleanly.
    del_br = client.delete(f"/admin/identity-branches/{fork['branch_id']}", headers=headers(admin))
    assert del_br.status_code == 200 and del_br.json()["deleted_checkpoints"] == 1

    # Can delete whole identity pattern cleanly without touching ledger.
    del_id = client.delete(f"/admin/identities/{cp0['identity_id']}", headers=headers(admin))
    assert del_id.status_code == 200 and del_id.json()["deleted_branches"] == 1
    assert client.get(f"/identity/agents/{cp0['identity_id']}").status_code == 404
    # Agent now has zero references and can be deleted.
    assert client.delete(f"/admin/agents/{alice['id']}", headers=headers(admin)).status_code == 200
    assert client.get("/ledger/summary").json()["is_balanced"] is True
    with db.transaction() as conn:
        for table in ("identities", "identity_branches", "identity_checkpoints", "identity_commitments", "identity_challenges"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
