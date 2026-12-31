import json
import secrets
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.auth import key_hash
from app.config import DISCLAIMER, Settings
from app.main import create_app
from conftest import agent, faucet, headers, me, send


def test_auth_and_one_time_key(sandbox):
    client, admin, db = sandbox
    alice = agent(client, admin, "Alice")
    bob = agent(client, admin, "Bob")
    assert client.get("/agents/me").status_code == 401
    assert client.get("/agents/me", headers=headers(admin)).status_code == 401
    assert client.get("/agents/me", headers=headers("invalid")).status_code == 401
    body = {"name": "Alice", "agent_class": "free"}
    for token in ("invalid", alice["api_key"]):
        send(client, token, "/admin/agents", "unauthorized", body, 401)
    response = client.post("/admin/agents", json=body, headers=headers(admin, "agent-Alice"))
    assert response.status_code == 201
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json() == {key: val for key, val in alice.items() if key != "api_key"}
    send(client, admin, "/admin/agents", "agent-Alice", {**body, "name": "changed"}, 409)
    with db.transaction() as conn:
        assert conn.execute("SELECT api_key_hash FROM accounts WHERE id = ?", (alice["id"],)).fetchone()[0] == key_hash(alice["api_key"])
        assert all(alice["api_key"] not in row[0] for row in conn.execute("SELECT response_json FROM requests"))
    assert me(client, bob["api_key"])["id"] == bob["id"]
    for route in ("/agents", "/ledger/entries", "/ledger/summary"):
        text = client.get(route).text
        assert "api_key" not in text and alice["api_key"] not in text and key_hash(alice["api_key"]) not in text
    assert DISCLAIMER in json.dumps(client.get("/openapi.json").json(), ensure_ascii=False)
    assert client.get("/docs").status_code == 200

    faucet(client, admin, 100, agent_id=alice["id"])
    faucet(client, admin, 100, "treasury")
    issue = send(client, admin, "/admin/loans", "loan", {"agent_id": alice["id"], "amount_micros": 50}, 201)
    assert me(client, bob["api_key"])["open_loans"] == []
    send(client, bob["api_key"], "/transactions/repay", "steal-loan", {"loan_id": issue["loan"]["id"], "amount_micros": 1}, 404)
    transfer = {"to_agent_id": alice["id"], "amount_micros": 1}
    send(client, bob["api_key"], "/transactions/transfer", "impersonate", {**transfer, "from_agent_id": alice["id"]}, 422)
    send(client, bob["api_key"], "/transactions/transfer", "impersonate", transfer, 409)
    assert me(client, alice["api_key"])["balance_micros"] == 150


@pytest.mark.parametrize("amount", [True, 1.0, "1", 0, -1, 10**15 + 1])
def test_strict_integer_money(sandbox, amount):
    client, admin, _ = sandbox
    send(client, admin, "/admin/faucet", "bad-amount", {"target": "treasury", "amount_micros": amount}, 422)


def test_missing_key(sandbox):
    client, admin, _ = sandbox
    assert client.post("/admin/faucet", headers=headers(admin), json={"target": "treasury", "amount_micros": 10}).status_code == 422


@pytest.mark.parametrize("value", [None, "", "   "])
def test_startup_fails_closed(monkeypatch, tmp_path, value):
    monkeypatch.chdir(tmp_path)
    if value is None:
        monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    else:
        monkeypatch.setenv("ADMIN_API_KEY", value)
    with pytest.raises(ValueError, match="ADMIN_API_KEY"), TestClient(create_app()):
        pytest.fail("Started without an admin key")


def test_starts_with_example_dotenv(tmp_path, monkeypatch):
    example = Path(__file__).resolve().parents[1] / ".env.example"
    secret = secrets.token_urlsafe(32)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    monkeypatch.delenv("LEDGER_DB_PATH", raising=False)
    Path(".env").write_text(example.read_text().replace("ADMIN_API_KEY=\n", f"ADMIN_API_KEY={secret}\n"))
    with TestClient(create_app()) as client:
        assert client.get("/health").json() == {"status": "ok"}
        assert client.get("/ledger/summary").json()["is_balanced"] is True
        assert agent(client, secret, "Dotenv")["name"] == "Dotenv"
    assert Path("ledger.db").is_file()


def test_request_limits_and_cors(tmp_path, monkeypatch):
    monkeypatch.setattr("app.main.monotonic", lambda: 0)
    settings = Settings(admin_api_key=secrets.token_urlsafe(32), db_path=str(tmp_path / "ledger.db"),
                        rate_limit_per_minute=4, max_body_bytes=10, cors_origins=("https://example.test",))
    with TestClient(create_app(settings)) as client:
        assert client.get("/health", headers={"Origin": "https://example.test"}).headers["Access-Control-Allow-Origin"] == "https://example.test"
        assert "Access-Control-Allow-Origin" not in client.get("/health", headers={"Origin": "https://other.test"}).headers
        assert client.post("/admin/faucet", content=b"x" * 11).status_code == 413
        assert client.post("/admin/faucet", content=iter([b"x" * 6, b"y" * 5])).status_code == 413
        response = client.get("/health")
        assert response.status_code == 429
        assert "Retry-After" in response.headers
