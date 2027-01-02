import io
import json
from email.message import Message

import pytest
from conftest import headers

from app import ledger, simulator


def test_simulator_page_served_with_security_headers(sandbox):
    client, admin, _ = sandbox
    resp = client.get("/simulator")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert "100.64.0.2:11434" in resp.text
    assert "Ollama" in resp.text and "OpenRouter" in resp.text
    assert admin not in resp.text


@pytest.mark.parametrize(
    "url,expected",
    [
        ("http://100.64.0.2:11434", "http://100.64.0.2:11434"),
        ("http://127.0.0.1:11434", "http://127.0.0.1:11434"),
        ("http://192.168.1.25:11434/", "http://192.168.1.25:11434"),
        ("http://localhost:11434", "http://localhost:11434"),
    ],
)
def test_validate_ollama_url_allows_private_and_tailscale(url, expected):
    assert simulator.validate_ollama_url(url) == expected


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://169.254.169.254:80",
        "https://evil.example.com:11434",
        "ftp://100.64.0.2:11434",
        "http://user:pass@100.64.0.2:11434",
        "http://100.64.0.2:11434/api/tags",
    ],
)
def test_validate_ollama_url_blocks_unsafe_targets(bad_url):
    with pytest.raises(ledger.LedgerError) as exc:
        simulator.validate_ollama_url(bad_url)
    assert exc.value.status == 422


def test_simulator_auth_and_openrouter_key_required(sandbox):
    client, admin, _ = sandbox
    body = {"provider": "scripted", "agent_count": 2, "rounds": 1}
    assert client.post("/admin/simulator/run", json=body).status_code == 401
    assert client.post("/admin/simulator/run", json=body, headers=headers("wrong")).status_code == 401
    assert client.get("/admin/simulator/ollama-models").status_code == 401

    resp = client.post(
        "/admin/simulator/run",
        json={"provider": "openrouter", "model": "openai/gpt-4o-mini", "agent_count": 2, "rounds": 1},
        headers=headers(admin),
    )
    assert resp.status_code == 422


def test_scripted_simulation_creates_agents_identities_and_stays_balanced(sandbox):
    client, admin, _ = sandbox
    resp = client.post(
        "/admin/simulator/run",
        headers=headers(admin),
        json={
            "provider": "scripted",
            "agent_count": 4,
            "rounds": 3,
            "starting_balance_micros": 2_000_000,
            "issue_loans": True,
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["is_balanced"] is True
    assert data["llm_calls"] == 0
    assert len(data["agents"]) == 4
    assert len(data["transcript"]) == 4 + 4 * 3

    for a in data["agents"]:
        reg = client.get(f"/identity/agents/{a['identity_id']}").json()
        assert reg["account_id"] == a["id"]
        assert all(b["chain_valid"] is True for b in reg["branches"])

    summary = client.get("/ledger/summary").json()
    assert summary["is_balanced"] is True
    assert summary["agent_counts"]["active"] + summary["agent_counts"]["hibernated"] == 4


def test_mocked_ollama_and_bad_json_fallback(sandbox, monkeypatch):
    client, admin, _ = sandbox
    calls = []

    class FakeResp:
        def __init__(self, payload):
            self.payload = payload

        def read(self):
            return json.dumps(self.payload).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=45):
        payload = json.loads(req.data.decode("utf-8"))
        assert payload["think"] is False
        assert payload["format"] == "json"
        assert payload["stream"] is False
        calls.append(req.full_url)
        if len(calls) == 1:
            return FakeResp({"message": {"content": '{"action":"compute","amount_micros":100000,"note":"test"}'}})
        return FakeResp({"message": {"content": "not json at all"}})

    monkeypatch.setattr(simulator.urllib.request, "urlopen", fake_urlopen)
    resp = client.post(
        "/admin/simulator/run",
        headers=headers(admin),
        json={
            "provider": "ollama",
            "ollama_base_url": "http://100.64.0.2:11434",
            "model": "llama3.2",
            "agent_count": 2,
            "rounds": 1,
            "starting_balance_micros": 1_000_000,
            "issue_loans": False,
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert all(url == "http://100.64.0.2:11434/api/chat" for url in calls)
    assert data["model"]["kind"] == "open"
    assert data["model"]["value"] == "ollama/llama3.2"
    assert data["llm_calls"] == 2
    assert data["is_balanced"] is True
    actions = [t["action"] for t in data["transcript"] if t["round"] == 1]
    assert actions == ["compute", "hold"]


def test_mocked_openrouter_never_persists_secret_key(sandbox, monkeypatch):
    client, admin, db = sandbox
    secret_or_key = "sk-or-v1-super-secret-test-key-12345"
    seen = []

    class FakeResp:
        def read(self):
            return json.dumps(
                {"choices": [{"message": {"content": '{"action":"hold","note":"observing"}'}}]}
            ).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=30):
        seen.append((req.full_url, req.get_header("Authorization")))
        return FakeResp()

    monkeypatch.setattr(simulator.urllib.request, "urlopen", fake_urlopen)
    resp = client.post(
        "/admin/simulator/run",
        headers=headers(admin),
        json={
            "provider": "openrouter",
            "openrouter_api_key": secret_or_key,
            "model": "meta-llama/llama-3.3-70b-instruct:free",
            "agent_count": 2,
            "rounds": 1,
            "issue_loans": False,
        },
    )
    assert resp.status_code == 200, resp.text
    assert secret_or_key not in resp.text
    assert all(url == simulator.OPENROUTER_CHAT_URL for url, _ in seen)
    assert all(auth == f"Bearer {secret_or_key}" for _, auth in seen)
    assert resp.json()["model"]["kind"] == "closed"

    with db.transaction() as conn:
        for table in ("accounts", "journal_entries", "requests", "identities", "identity_checkpoints"):
            rows = conn.execute(f"SELECT * FROM {table}").fetchall()
            for row in rows:
                assert secret_or_key not in str(tuple(row))


def test_langsmith_traces_per_agent_hierarchy_and_secret_safety(sandbox, monkeypatch):
    client, admin, db = sandbox
    ls_key = "lsv2_pt_secret_langsmith_test_key"
    ls_events = []

    class FakeResp:
        def read(self):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=5):
        if "smith.langchain.com" in req.full_url:
            ls_events.append((req.get_method(), req.full_url, req.get_header("X-api-key"), json.loads(req.data.decode())))
        return FakeResp()

    monkeypatch.setattr(simulator.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr("app.langsmith.urllib.request.urlopen", fake_urlopen)

    resp = client.post(
        "/admin/simulator/run",
        headers=headers(admin),
        json={
            "provider": "scripted",
            "agent_count": 2,
            "rounds": 2,
            "issue_loans": False,
            "langsmith_api_key": ls_key,
            "langsmith_project": "guild-test",
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert ls_key not in resp.text
    assert data["is_balanced"] is True
    assert data["langsmith"]["enabled"] is True
    assert data["langsmith"]["project"] == "guild-test"
    assert data["langsmith"]["error_count"] == 0

    creates = [payload for method, _, _, payload in ls_events if method == "POST"]
    patches = [payload for method, _, _, payload in ls_events if method == "PATCH"]
    assert all(key == ls_key for _, _, key, _ in ls_events)

    # 1 root chain + 2 agent chains + 4 action tool spans (2 agents x 2 rounds).
    assert len(creates) == 7
    assert len(patches) == 7
    root = creates[0]
    assert root["run_type"] == "chain" and "parent_run_id" not in root
    trace_id = root["trace_id"]
    agent_runs = [c for c in creates if c["name"].startswith("agent:")]
    tool_runs = [c for c in creates if c["run_type"] == "tool"]
    assert len(agent_runs) == 2
    assert len(tool_runs) == 4
    agent_ids = {a["id"] for a in agent_runs}
    assert all(a["parent_run_id"] == root["id"] and a["trace_id"] == trace_id for a in agent_runs)
    assert all(t["parent_run_id"] in agent_ids and t["trace_id"] == trace_id for t in tool_runs)
    assert all(a["dotted_order"].startswith(root["dotted_order"] + ".") for a in agent_runs)
    assert all("trace_id" in p and "dotted_order" in p for p in patches)
    start_by_id = {c["id"]: c["start_time"] for c in creates}
    patch_by_order = {p["dotted_order"]: p for p in patches}
    for c in creates:
        assert patch_by_order[c["dotted_order"]]["start_time"] == start_by_id[c["id"]]
    child_patches = [p for p in patches if "." in p["dotted_order"]]
    assert child_patches and all("parent_run_id" in p for p in child_patches)
    assert {a["trace_run_id"] for a in data["agents"]} == agent_ids

    with db.transaction() as conn:
        for table in ("accounts", "journal_entries", "requests", "identities", "identity_checkpoints"):
            for row in conn.execute(f"SELECT * FROM {table}").fetchall():
                assert ls_key not in str(tuple(row))


def test_langsmith_errors_never_abort_simulation(sandbox, monkeypatch):
    client, admin, _ = sandbox

    def broken_urlopen(req, timeout=5):
        raise simulator.urllib.error.HTTPError(
            req.full_url, 401, "Unauthorized", Message(), io.BytesIO(b'{"detail":"Invalid token"}')
        )

    monkeypatch.setattr("app.langsmith.urllib.request.urlopen", broken_urlopen)
    resp = client.post(
        "/admin/simulator/run",
        headers=headers(admin),
        json={
            "provider": "scripted",
            "agent_count": 2,
            "rounds": 1,
            "langsmith_api_key": "lsv2_pt_offline",
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["is_balanced"] is True
    assert data["langsmith"]["enabled"] is True
    assert data["langsmith"]["error_count"] > 0
    assert any("HTTP 401" in err and "Invalid token" in err for err in data["langsmith"]["errors"])
