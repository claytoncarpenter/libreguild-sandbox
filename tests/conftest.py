import secrets

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def headers(token, key=None):
    result = {"Authorization": f"Bearer {token}"}
    if key is not None:
        result["Idempotency-Key"] = key
    return result


@pytest.fixture
def sandbox(tmp_path):
    token = secrets.token_urlsafe(32)
    settings = Settings(admin_api_key=token, db_path=str(tmp_path / "ledger.db"))
    app = create_app(settings)
    with TestClient(app) as client:
        yield client, token, app.state.db


def send(client, token, url, key, body=None, status=200):
    response = client.post(url, json=body, headers=headers(token, key))
    assert response.status_code == status, response.text
    return response.json()


def agent(client, token, name, agent_class="free"):
    return send(client, token, "/admin/agents", f"agent-{name}", {"name": name, "agent_class": agent_class}, 201)


def faucet(client, token, amount, key="deposit", agent_id=None):
    body = {"target": "treasury", "amount_micros": amount}
    if agent_id is not None:
        body.update(target="agent", agent_id=agent_id)
    return send(client, token, "/admin/faucet", key, body)


def me(client, token):
    response = client.get("/agents/me", headers=headers(token))
    assert response.status_code == 200
    return response.json()
