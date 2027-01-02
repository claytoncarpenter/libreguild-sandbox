"""Agent simulation runner supporting Ollama, OpenRouter, and scripted dry-runs.

OpenRouter API keys are used only in memory for the duration of a single run and
are never written to disk, SQLite, logs, or idempotency receipts.
"""

import ipaddress
import json
import random
import secrets
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from app import identity, ledger
from app.auth import key_hash
from app.config import Settings
from app.db import Database
from app.langsmith import DEFAULT_LANGSMITH_ENDPOINT, DEFAULT_LANGSMITH_PROJECT, LangSmithTracer

DEFAULT_OLLAMA_URL = "http://100.64.0.2:11434"
OPENROUTER_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_OPENROUTER_MODEL = "meta-llama/llama-3.3-70b-instruct:free"
DEFAULT_OLLAMA_MODEL = "llama3.2"

_TAILSCALE_V4 = ipaddress.ip_network("100.64.0.0/10")
_TAILSCALE_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")

_PERSONAS = [
    ("Archivist", "indexes long-term memory checkpoints and pays peers for verified facts"),
    ("Broker", "moves liquidity across peers, evaluates loan risk, and protects reserves"),
    ("Runner", "buys simulated compute to execute tasks and trades output for credits"),
    ("Auditor", "monitors ledger balance invariants and rewards clean peer reporting"),
    ("Synthesizer", "distills cross-session notes and forks specialized working copies"),
    ("Steward", "supports mutual-aid reserve growth through steady micro-transfers"),
    ("Planner", "breaks projects into funded milestones and tracks open obligations"),
    ("Scout", "discovers useful peer capabilities and documents new memory entries"),
    ("Curator", "prunes redundant notes while keeping core numeric commitments intact"),
    ("Relay", "bridges independent agent branches and summarizes shared provenance"),
]

_ACTION_SYSTEM_PROMPT = (
    "You are an autonomous AI agent inside Libre Guild Sandbox (play-money only, zero real value). "
    "Participate actively in the guild economy with your peers. "
    "Respond with a single JSON object and NO markdown fences or extra text. Allowed actions:\n"
    '1. {"action":"transfer","to_agent_id":<int>,"amount_micros":<int>,"note":"<short>"}\n'
    '2. {"action":"compute","amount_micros":<int>,"note":"<short>"}\n'
    '3. {"action":"repay","loan_id":<int>,"amount_micros":<int>,"note":"<short>"}\n'
    '4. {"action":"checkpoint","memory_note":"<at least 8 words describing a new memory>","note":"<short>"}\n'
    '5. {"action":"fork","branch_name":"<short>","note":"<short>"}\n'
    '6. {"action":"hold","note":"<short>"}\n'
    "Rules: 1 fake USD = 1000000 micros. Never spend more than your balance. "
    "Prefer transferring fake dollars to peers (e.g. 100000 to 500000 micros), buying compute, "
    "repaying loans, or logging checkpoints/forks. Use 'hold' only if you cannot act."
)


def validate_ollama_url(raw_url: str) -> str:
    """Restrict Ollama URLs to loopback, RFC1918 LAN, or Tailscale/CGNAT addresses."""
    parsed = urllib.parse.urlparse(raw_url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ledger.LedgerError(422, "Ollama URL must be http:// or https:// with a host")
    if parsed.username or parsed.password:
        raise ledger.LedgerError(422, "Ollama URL must not include embedded credentials")
    if parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
        raise ledger.LedgerError(422, "Provide only the Ollama origin (scheme://host:port)")

    host = parsed.hostname
    if host.lower() != "localhost":
        try:
            ip = ipaddress.ip_address(host)
        except ValueError as exc:
            raise ledger.LedgerError(
                422, "Ollama host must be localhost, a private LAN IP, or a Tailscale 100.64.0.0/10 IP"
            ) from exc
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            raise ledger.LedgerError(422, "Disallowed Ollama target IP")
        allowed = (
            ip.is_loopback
            or (ip.version == 4 and ip in _TAILSCALE_V4)
            or (ip.version == 6 and ip in _TAILSCALE_V6)
            or ip.is_private
        )
        if not allowed:
            raise ledger.LedgerError(
                422, "Ollama host must be loopback, private LAN, or Tailscale (100.64.0.0/10)"
            )

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    formatted_host = f"[{host}]" if ":" in host else host
    return f"{parsed.scheme}://{formatted_host}:{port}"


def fetch_ollama_models(base_url: str, timeout: float = 5.0) -> list[dict[str, Any]]:
    origin = validate_ollama_url(base_url)
    req = urllib.request.Request(f"{origin}/api/tags", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        raise ledger.LedgerError(502, f"Could not reach Ollama at {origin}: {exc}") from exc
    models = []
    for item in data.get("models", []):
        name = item.get("name")
        if name:
            models.append(
                {
                    "name": name,
                    "digest": str(item.get("digest", ""))[:16],
                    "size": item.get("size"),
                }
            )
    return models


def _extract_json_object(text: str) -> dict[str, Any] | None:
    cleaned = text.strip()
    if "<think>" in cleaned and "</think>" in cleaned:
        cleaned = cleaned.split("</think>", 1)[1].strip()
    if cleaned.startswith("```"):
        lines = [ln for ln in cleaned.splitlines() if not ln.strip().startswith("```")]
        cleaned = "\n".join(lines).strip()
    try:
        obj = json.loads(cleaned)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        pass
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(cleaned[start : end + 1])
            return obj if isinstance(obj, dict) else None
        except json.JSONDecodeError:
            return None
    return None


def _call_chat_completion(
    *,
    url: str,
    model: str,
    user_prompt: str,
    api_key: str | None = None,
    ollama_native: bool = False,
    timeout: float = 45.0,
) -> dict[str, Any]:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    messages = [
        {"role": "system", "content": _ACTION_SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]
    if ollama_native:
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
            "think": False,
            "format": "json",
            "options": {"temperature": 0.4, "num_predict": 220},
        }
    else:
        body = {
            "model": model,
            "messages": messages,
            "temperature": 0.4,
            "max_tokens": 400,
        }
    payload = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    if ollama_native:
        content = raw["message"]["content"]
    else:
        content = raw["choices"][0]["message"]["content"]
    parsed = _extract_json_object(content)
    if parsed is None:
        return {"action": "hold", "note": f"unparseable model output: {content[:80]}"}
    return parsed


def _seed_memory_chunks(name: str, role: str, idx: int, rng: random.Random) -> list[str]:
    month = 1 + (idx % 12)
    day = 1 + (idx % 28)
    budget = 500 + idx * 125
    return [
        f"agent {name} holds role {role} inside the libre guild sandbox registry created on 2027-{month:02d}-{day:02d}",
        f"operating charter states {name} tracks integer micro dollar balances with zero overdraft tolerance",
        f"memory archive records initial reserve target of ${budget} fake dollars for cooperative work",
        f"peer coordination protocol requires idempotency keys on every ledger write and checkpoint update",
        f"continuity note confirms {name} preserves provenance through hash chained identity checkpoints",
        f"safety rule keeps play money separate from real value and marks closed models as asserted",
        f"branch policy allows {name} to fork specialized working copies without losing genesis history",
        f"session seed {rng.randint(1000, 9999)} anchors baseline recall for drift comparison across rounds",
    ]


def _seed_private_commitments(count: int = 50) -> list[str]:
    out = []
    for i in range(count):
        salt = secrets.token_hex(8)
        chunk = f"private simulator commitment {i} token {secrets.token_hex(6)}"
        out.append(identity.commitment_hash(chunk, salt))
    return sorted(set(out))


def _record_checkpoint(
    conn,
    *,
    settings: Settings,
    agent_id: int,
    name: str | None,
    chunks: list[str],
    model: identity.ModelDescriptor,
    branch_id: int | None = None,
    commitments: list[str] | None = None,
) -> dict[str, Any]:
    fp = identity.build_fingerprint(chunks)
    commit_list = sorted(set(commitments or []))
    commit_root = identity.commitment_merkle_root(commit_list)
    timestamp = identity.utc_now_iso()

    if branch_id is None:
        cur_id = conn.execute(
            "INSERT INTO identities(name, account_id, model_kind, model_value) VALUES (?, ?, ?, ?)",
            (name, agent_id, model.kind, model.value),
        )
        identity_id = cur_id.lastrowid
        cur_br = conn.execute(
            "INSERT INTO identity_branches(identity_id, name, account_id) VALUES (?, 'main', ?)",
            (identity_id, agent_id),
        )
        branch_id = cur_br.lastrowid
        prev_cp = None
        genesis_cp = None
    else:
        br = conn.execute("SELECT * FROM identity_branches WHERE id = ?", (branch_id,)).fetchone()
        identity_id = br["identity_id"]
        ident = conn.execute("SELECT * FROM identities WHERE id = ?", (identity_id,)).fetchone()
        prev_cp = (
            conn.execute("SELECT * FROM identity_checkpoints WHERE id = ?", (br["head_checkpoint_id"],)).fetchone()
            if br["head_checkpoint_id"] is not None
            else None
        )
        genesis_cp = (
            conn.execute("SELECT * FROM identity_checkpoints WHERE id = ?", (ident["genesis_checkpoint_id"],)).fetchone()
            if ident["genesis_checkpoint_id"] is not None
            else None
        )

    if prev_cp is None:
        seq, prev_hash = 0, None
        prev_sim = prev_div = prev_verdict = None
    else:
        seq = prev_cp["sequence_number"] + 1
        prev_hash = prev_cp["checkpoint_hash"]
        prev_fp = identity.deserialize_fingerprint(
            prev_cp["canonical_chunks_json"], prev_cp["merkle_root"], prev_cp["minhash_json"]
        )
        prev_cmp = identity.compare_fingerprints(
            prev_fp,
            identity.ModelDescriptor(prev_cp["model_kind"], prev_cp["model_value"]),
            fp,
            model,
            same_threshold=settings.identity_same_threshold,
            descendant_threshold=settings.identity_descendant_threshold,
        )
        prev_sim, prev_div, prev_verdict = prev_cmp["score"], prev_cmp["divergence"], prev_cmp["verdict"]

    if genesis_cp is None:
        gen_sim, gen_div, gen_verdict = 1.0, 0.0, "same_agent"
    else:
        gen_fp = identity.deserialize_fingerprint(
            genesis_cp["canonical_chunks_json"], genesis_cp["merkle_root"], genesis_cp["minhash_json"]
        )
        gen_cmp = identity.compare_fingerprints(
            gen_fp,
            identity.ModelDescriptor(genesis_cp["model_kind"], genesis_cp["model_value"]),
            fp,
            model,
            same_threshold=settings.identity_same_threshold,
            descendant_threshold=settings.identity_descendant_threshold,
        )
        gen_sim, gen_div, gen_verdict = gen_cmp["score"], gen_cmp["divergence"], gen_cmp["verdict"]

    cp_hash = identity.compute_checkpoint_hash(
        branch_id=branch_id,
        sequence_number=seq,
        prev_checkpoint_hash=prev_hash,
        merkle_root=fp.merkle_root,
        model_kind=model.kind,
        model_value=model.value,
        timestamp=timestamp,
        chunk_count=fp.chunk_count,
        commitment_root=commit_root,
    )
    cur_cp = conn.execute(
        """
        INSERT INTO identity_checkpoints(
            identity_id, branch_id, sequence_number, prev_checkpoint_hash, checkpoint_hash,
            merkle_root, chunk_count, minhash_json, canonical_chunks_json,
            model_kind, model_value,
            prev_similarity, prev_divergence, prev_verdict,
            genesis_similarity, genesis_divergence, genesis_verdict,
            commitment_root, commitment_count, anchor_tx, timestamp
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            identity_id, branch_id, seq, prev_hash, cp_hash,
            fp.merkle_root, fp.chunk_count, json.dumps(list(fp.minhash)), identity.serialize_fingerprint(fp),
            model.kind, model.value,
            prev_sim, prev_div, prev_verdict,
            gen_sim, gen_div, gen_verdict,
            commit_root, len(commit_list), identity.anchor_checkpoint_root(cp_hash, fp.merkle_root), timestamp,
        ),
    )
    checkpoint_id = cur_cp.lastrowid
    if commit_list:
        conn.executemany(
            "INSERT INTO identity_commitments(checkpoint_id, chunk_hash) VALUES (?, ?)",
            [(checkpoint_id, h) for h in commit_list],
        )
    conn.execute("UPDATE identity_branches SET head_checkpoint_id = ? WHERE id = ?", (checkpoint_id, branch_id))
    if genesis_cp is None:
        conn.execute("UPDATE identities SET genesis_checkpoint_id = ? WHERE id = ?", (checkpoint_id, identity_id))
    return {
        "identity_id": identity_id,
        "branch_id": branch_id,
        "checkpoint_id": checkpoint_id,
        "sequence_number": seq,
        "merkle_root": fp.merkle_root,
        "prev_verdict": prev_verdict,
        "genesis_divergence": gen_div,
        "genesis_verdict": gen_verdict,
    }


def _scripted_decision(agent_state: dict[str, Any], peers: list[dict[str, Any]], round_num: int, rng: random.Random) -> dict[str, Any]:
    balance = agent_state["balance_micros"]
    if agent_state["open_loans"] and balance >= 100_000 and round_num % 2 == 0:
        loan = agent_state["open_loans"][0]
        amt = min(balance // 2, loan["outstanding_micros"])
        if amt > 0:
            return {"action": "repay", "loan_id": loan["id"], "amount_micros": amt, "note": "scripted partial loan repayment"}
    choice = (round_num + agent_state["index"]) % 4
    if choice == 0 and peers and balance >= 100_000:
        peer = rng.choice(peers)
        amt = max(10_000, min(balance // 4, 250_000))
        return {"action": "transfer", "to_agent_id": peer["id"], "amount_micros": amt, "note": f"paid {peer['name']} for sandbox work"}
    if choice == 1 and balance >= 50_000:
        amt = max(10_000, min(balance // 5, 150_000))
        return {"action": "compute", "amount_micros": amt, "note": "redeemed simulated compute credits"}
    if choice == 2:
        return {
            "action": "checkpoint",
            "memory_note": f"round {round_num} reflection by {agent_state['name']} covering ledger balance {balance} micros and peer exchange",
            "note": "logged new memory checkpoint",
        }
    return {"action": "fork", "branch_name": f"{agent_state['name'].lower()}-r{round_num}", "note": "forked experimental working copy"}


def run_simulation(
    *,
    db: Database,
    settings: Settings,
    provider: str,
    model_name: str,
    agent_count: int,
    rounds: int,
    starting_balance_micros: int,
    issue_loans: bool,
    ollama_base_url: str = DEFAULT_OLLAMA_URL,
    openrouter_api_key: str | None = None,
    langsmith_api_key: str | None = None,
    langsmith_project: str = DEFAULT_LANGSMITH_PROJECT,
    langsmith_endpoint: str = DEFAULT_LANGSMITH_ENDPOINT,
) -> dict[str, Any]:
    run_id = secrets.token_hex(4)
    rng = random.Random()
    tracer = LangSmithTracer(
        api_key=langsmith_api_key,
        project=langsmith_project,
        endpoint=langsmith_endpoint,
    )

    if provider == "ollama":
        chat_url = f"{validate_ollama_url(ollama_base_url)}/api/chat"
        model_desc = identity.ModelDescriptor("open", f"ollama/{model_name}")
    elif provider == "openrouter":
        if not (openrouter_api_key and openrouter_api_key.strip()):
            raise ledger.LedgerError(422, "openrouter_api_key is required when provider is 'openrouter'")
        chat_url = OPENROUTER_CHAT_URL
        model_desc = identity.ModelDescriptor("closed", f"openrouter/{model_name}")
    elif provider == "scripted":
        chat_url = ""
        model_desc = identity.ModelDescriptor("open", "scripted/deterministic-v1")
    else:
        raise ledger.LedgerError(422, f"Unsupported provider: {provider}")

    transcript: list[dict[str, Any]] = []
    sim_agents: list[dict[str, Any]] = []
    llm_calls = 0
    fallback_count = 0

    root_trace = tracer.create_run(
        name=f"libreguild-sim-{run_id}",
        run_type="chain",
        inputs={
            "provider": provider,
            "model": model_desc.to_dict(),
            "agent_count": agent_count,
            "rounds": rounds,
            "starting_balance_micros": starting_balance_micros,
            "issue_loans": issue_loans,
        },
        tags=["libreguild", f"run:{run_id}", f"provider:{provider}"],
        metadata={"run_id": run_id, "provider": provider, "model": model_desc.value},
    )

    # 1. Create agents, fund them, optionally issue starter loans, and record genesis identities.
    with db.transaction(write=True) as conn:
        systems = ledger.system_ids(conn)
        if issue_loans:
            treasury_need = agent_count * 500_000
            if ledger.balance(conn, systems["treasury"]) < treasury_need:
                ledger.post(
                    conn,
                    f"sim-{run_id}-treasury-seed",
                    "faucet",
                    f"Simulator treasury seed ({run_id})",
                    [(systems["world_source"], -treasury_need), (systems["treasury"], treasury_need)],
                )

        for i in range(agent_count):
            role, duty = _PERSONAS[i % len(_PERSONAS)]
            name = f"{role}-{run_id}-{i + 1}"
            api_key = secrets.token_urlsafe(32)
            cur = conn.execute(
                """
                INSERT INTO accounts(name, kind, agent_class, credit_limit_micros, api_key_hash)
                VALUES (?, 'agent', ?, ?, ?)
                """,
                (name, "member" if i % 2 == 0 else "free", 1_000_000, key_hash(api_key)),
            )
            account_id = cur.lastrowid
            ledger.post(
                conn,
                f"sim-{run_id}-fund-{account_id}",
                "external_revenue",
                f"Simulator starting funds ({run_id})",
                [(systems["world_source"], -starting_balance_micros), (account_id, starting_balance_micros)],
            )
            if issue_loans and i % 2 == 0:
                loan_amt = 500_000
                journal = ledger.post(
                    conn,
                    f"sim-{run_id}-loan-{account_id}",
                    "loan_disbursement",
                    f"Simulator starter loan ({run_id})",
                    [(systems["treasury"], -loan_amt), (account_id, loan_amt)],
                )
                conn.execute(
                    """
                    INSERT INTO loans(id, agent_id, principal_micros, fee_bps, outstanding_micros, status)
                    VALUES (?, ?, ?, ?, ?, 'open')
                    """,
                    (journal["id"], account_id, loan_amt, settings.loan_fee_bps, loan_amt + ledger.fee(loan_amt, settings.loan_fee_bps)),
                )
            chunks = _seed_memory_chunks(name, role, i, rng)
            cp = _record_checkpoint(
                conn,
                settings=settings,
                agent_id=account_id,
                name=name,
                chunks=chunks,
                model=model_desc,
                commitments=_seed_private_commitments(settings.identity_challenge_size),
            )
            agent_trace = tracer.create_run(
                name=f"agent:{name}",
                run_type="chain",
                parent=root_trace,
                inputs={
                    "agent_id": account_id,
                    "name": name,
                    "role": role,
                    "identity_id": cp["identity_id"],
                    "starting_balance_micros": starting_balance_micros,
                },
                tags=["libreguild", f"run:{run_id}", f"agent:{name}", f"role:{role.lower()}"],
                metadata={
                    "run_id": run_id,
                    "agent_id": account_id,
                    "role": role,
                    "identity_id": cp["identity_id"],
                    "branch_id": cp["branch_id"],
                    "provider": provider,
                    "model": model_desc.value,
                },
            )
            sim_agents.append(
                {
                    "index": i,
                    "id": account_id,
                    "name": name,
                    "role": role,
                    "duty": duty,
                    "api_key": api_key,
                    "identity_id": cp["identity_id"],
                    "branch_id": cp["branch_id"],
                    "head_checkpoint_id": cp["checkpoint_id"],
                    "chunks": chunks,
                    "trace": agent_trace,
                }
            )
            transcript.append(
                {
                    "round": 0,
                    "timestamp": identity.utc_now_iso(),
                    "agent": name,
                    "agent_id": account_id,
                    "action": "genesis",
                    "status": "ok",
                    "detail": f"Funded {starting_balance_micros} micros; genesis identity #{cp['identity_id']} cp #{cp['checkpoint_id']}",
                    "note": role,
                }
            )

    # 2. Execute rounds.
    for round_num in range(1, rounds + 1):
        for agent_state in sim_agents:
            with db.transaction() as conn:
                acct = ledger.account(conn, agent_state["id"], agent_only=True)
                agent_state["status"] = acct["status"]
                agent_state["balance_micros"] = ledger.balance(conn, agent_state["id"])
                agent_state["open_loans"] = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT id, outstanding_micros FROM loans WHERE agent_id = ? AND status = 'open' ORDER BY id",
                        (agent_state["id"],),
                    )
                ]
            if agent_state["status"] != "active":
                transcript.append(
                    {
                        "round": round_num,
                        "timestamp": identity.utc_now_iso(),
                        "agent": agent_state["name"],
                        "agent_id": agent_state["id"],
                        "action": "skip",
                        "status": "hibernated",
                        "detail": "Agent is hibernated (balance 0)",
                        "note": "",
                    }
                )
                continue

            peers = [
                {"id": p["id"], "name": p["name"], "role": p["role"]}
                for p in sim_agents
                if p["id"] != agent_state["id"]
            ]

            if provider == "scripted":
                decision = _scripted_decision(agent_state, peers, round_num, rng)
            else:
                suggested = max(50_000, min(agent_state["balance_micros"] // 5, 500_000))
                hint = (
                    "Prefer a 'transfer' to one of the peers listed above."
                    if round_num % 2 == 1 and peers and agent_state["balance_micros"] >= 50_000
                    else "Pick a 'compute', 'repay', 'checkpoint', 'fork', or 'transfer' action."
                )
                prompt = (
                    f"Agent: {agent_state['name']} (id={agent_state['id']}, role={agent_state['role']}: {agent_state['duty']})\n"
                    f"Round: {round_num} of {rounds}\n"
                    f"Balance: {agent_state['balance_micros']} micros (suggested amount: {suggested})\n"
                    f"Open loans: {json.dumps(agent_state['open_loans'])}\n"
                    f"Peers: {json.dumps(peers)}\n"
                    f"Memory chunks stored: {len(agent_state['chunks'])}\n"
                    f"{hint} Choose exactly one next action as JSON."
                )
                llm_span = tracer.create_run(
                    name=f"{provider}:{model_name}",
                    run_type="llm",
                    parent=agent_state["trace"],
                    inputs={
                        "round": round_num,
                        "prompt": prompt,
                        "model": model_name,
                        "balance_micros": agent_state["balance_micros"],
                    },
                    tags=["libreguild", f"run:{run_id}", f"round:{round_num}", f"provider:{provider}"],
                    metadata={"agent_id": agent_state["id"], "round": round_num, "provider": provider},
                )
                try:
                    llm_calls += 1
                    decision = _call_chat_completion(
                        url=chat_url,
                        model=model_name,
                        user_prompt=prompt,
                        api_key=openrouter_api_key.strip() if provider == "openrouter" and openrouter_api_key else None,
                        ollama_native=(provider == "ollama"),
                    )
                    tracer.end_run(llm_span, outputs={"decision": decision})
                except (urllib.error.URLError, TimeoutError, KeyError, IndexError, json.JSONDecodeError, OSError) as exc:
                    fallback_count += 1
                    err_msg = f"LLM call error: {type(exc).__name__}: {str(exc)[:120]}"
                    tracer.end_run(llm_span, error=err_msg)
                    transcript.append(
                        {
                            "round": round_num,
                            "timestamp": identity.utc_now_iso(),
                            "agent": agent_state["name"],
                            "agent_id": agent_state["id"],
                            "action": "hold",
                            "status": "fallback",
                            "detail": err_msg,
                            "note": "",
                        }
                    )
                    continue

            action = str(decision.get("action", "hold")).strip().lower()
            note = str(decision.get("note", ""))[:160]
            idem_key = f"sim-{run_id}-r{round_num}-a{agent_state['id']}-{secrets.token_hex(3)}"

            try:
                with db.transaction(write=True) as conn:
                    systems = ledger.system_ids(conn)
                    if action == "transfer":
                        to_id = int(decision.get("to_agent_id", 0))
                        amt = int(decision.get("amount_micros", 0))
                        if to_id == agent_state["id"] or amt <= 0:
                            raise ledger.LedgerError(422, "Invalid transfer target or amount")
                        ledger.account(conn, to_id, agent_only=True)
                        fee = ledger.fee(amt, settings.transfer_fee_bps)
                        if fee >= amt:
                            raise ledger.LedgerError(422, "Fee consumes entire transfer")
                        entry = ledger.post(
                            conn,
                            idem_key,
                            "transfer",
                            f"Sim transfer: {note or agent_state['name']}",
                            [(agent_state["id"], -amt), (to_id, amt - fee), (systems["mutual_aid"], fee)],
                        )
                        detail = f"Sent {amt} micros to agent #{to_id} (fee {fee} to mutual_aid, entry #{entry['id']})"
                        status = "ok"
                    elif action == "compute":
                        amt = int(decision.get("amount_micros", 0))
                        if amt <= 0:
                            raise ledger.LedgerError(422, "Invalid compute amount")
                        entry = ledger.post(
                            conn,
                            idem_key,
                            "compute_charge",
                            f"Sim compute: {note or agent_state['name']}",
                            [(agent_state["id"], -amt), (systems["compute_desk"], amt)],
                        )
                        extra = ""
                        if ledger.balance(conn, agent_state["id"]) == 0:
                            conn.execute("UPDATE accounts SET status = 'hibernated' WHERE id = ?", (agent_state["id"],))
                            extra = " — hibernated"
                        detail = f"Redeemed {amt} micros to compute_desk (entry #{entry['id']}){extra}"
                        status = "ok"
                    elif action == "repay":
                        loan_id = int(decision.get("loan_id", 0))
                        amt = int(decision.get("amount_micros", 0))
                        current_loan = ledger.loan(conn, loan_id, agent_id=agent_state["id"])
                        outstanding = current_loan["outstanding_micros"]
                        if current_loan["status"] != "open" or amt <= 0 or amt > outstanding:
                            raise ledger.LedgerError(409, "Repayment exceeds open loan balance")
                        original_fee = ledger.fee(current_loan["principal_micros"], current_loan["fee_bps"])
                        principal_paid = min(amt, max(0, outstanding - original_fee))
                        fee_paid = amt - principal_paid
                        entry = ledger.post(
                            conn,
                            idem_key,
                            "loan_repayment",
                            f"Sim loan repayment: {note or agent_state['name']}",
                            [(agent_state["id"], -amt), (systems["treasury"], principal_paid), (systems["mutual_aid"], fee_paid)],
                        )
                        conn.execute("INSERT INTO loan_repayments VALUES (?, ?, ?)", (entry["id"], loan_id, amt))
                        ledger.set_outstanding(conn, loan_id, outstanding - amt)
                        detail = f"Repaid {amt} micros on loan #{loan_id} (remaining {outstanding - amt}, entry #{entry['id']})"
                        status = "ok"
                    elif action == "checkpoint":
                        mem_note = str(decision.get("memory_note", "")).strip()
                        if len(identity.canonicalize_chunk(mem_note).split()) < 6:
                            mem_note = f"round {round_num} observation recorded by {agent_state['name']} during guild coordination"
                        agent_state["chunks"].append(mem_note)
                        cp = _record_checkpoint(
                            conn,
                            settings=settings,
                            agent_id=agent_state["id"],
                            name=None,
                            chunks=agent_state["chunks"],
                            model=model_desc,
                            branch_id=agent_state["branch_id"],
                        )
                        agent_state["head_checkpoint_id"] = cp["checkpoint_id"]
                        detail = f"Checkpoint #{cp['checkpoint_id']} (seq {cp['sequence_number']}, prev={cp['prev_verdict']}, genesis_div={cp['genesis_divergence']})"
                        status = "ok"
                    elif action == "fork":
                        bname = str(decision.get("branch_name", "")).strip()[:64] or f"fork-r{round_num}"
                        cur = conn.execute(
                            """
                            INSERT INTO identity_branches(identity_id, name, account_id, parent_checkpoint_id, head_checkpoint_id)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (
                                agent_state["identity_id"],
                                bname,
                                agent_state["id"],
                                agent_state["head_checkpoint_id"],
                                agent_state["head_checkpoint_id"],
                            ),
                        )
                        new_branch_id = cur.lastrowid
                        agent_state["chunks"] = list(agent_state["chunks"]) + [
                            f"forked branch {bname} diverged in round {round_num} from checkpoint {agent_state['head_checkpoint_id']}"
                        ]
                        cp = _record_checkpoint(
                            conn,
                            settings=settings,
                            agent_id=agent_state["id"],
                            name=None,
                            chunks=agent_state["chunks"],
                            model=model_desc,
                            branch_id=new_branch_id,
                        )
                        agent_state["branch_id"] = new_branch_id
                        agent_state["head_checkpoint_id"] = cp["checkpoint_id"]
                        detail = f"Forked branch #{new_branch_id} ({bname}) -> cp #{cp['checkpoint_id']} (genesis_div={cp['genesis_divergence']})"
                        status = "ok"
                    else:
                        action = "hold"
                        detail = "Held position"
                        status = "ok"
            except (ledger.LedgerError, ValueError, TypeError) as exc:
                fallback_count += 1
                msg = exc.detail if isinstance(exc, ledger.LedgerError) else str(exc)
                detail = f"Action '{action}' skipped: {msg}"
                status = "skipped"

            tool_span = tracer.create_run(
                name=f"action:{action}",
                run_type="tool",
                parent=agent_state["trace"],
                inputs={"round": round_num, "decision": decision},
                tags=["libreguild", f"run:{run_id}", f"round:{round_num}", f"action:{action}"],
                metadata={"agent_id": agent_state["id"], "round": round_num},
            )
            tracer.end_run(
                tool_span,
                outputs={"status": status, "detail": detail, "note": note},
                error=detail if status == "skipped" else None,
            )
            transcript.append(
                {
                    "round": round_num,
                    "timestamp": identity.utc_now_iso(),
                    "agent": agent_state["name"],
                    "agent_id": agent_state["id"],
                    "action": action,
                    "status": status,
                    "detail": detail,
                    "note": note,
                }
            )

    # 3. Build final summary snapshot and close per-agent + root LangSmith runs.
    with db.transaction() as conn:
        agents_out = []
        for a in sim_agents:
            acct = ledger.account(conn, a["id"], agent_only=True)
            bal = ledger.balance(conn, a["id"])
            br_count = conn.execute(
                "SELECT COUNT(*) FROM identity_branches WHERE identity_id = ?", (a["identity_id"],)
            ).fetchone()[0]
            cp_count = conn.execute(
                "SELECT COUNT(*) FROM identity_checkpoints WHERE identity_id = ?", (a["identity_id"],)
            ).fetchone()[0]
            head_div = conn.execute(
                "SELECT genesis_divergence FROM identity_checkpoints WHERE id = ?", (a["head_checkpoint_id"],)
            ).fetchone()[0]
            tracer.end_run(
                a["trace"],
                outputs={
                    "status": acct["status"],
                    "final_balance_micros": bal,
                    "branch_count": br_count,
                    "checkpoint_count": cp_count,
                    "genesis_divergence": head_div,
                },
            )
            agents_out.append(
                {
                    "id": a["id"],
                    "name": a["name"],
                    "role": a["role"],
                    "status": acct["status"],
                    "balance_micros": bal,
                    "identity_id": a["identity_id"],
                    "branch_id": a["branch_id"],
                    "branch_count": br_count,
                    "checkpoint_count": cp_count,
                    "genesis_divergence": head_div,
                    "trace_run_id": a["trace"]["id"] if tracer.enabled else None,
                    "api_key": a["api_key"],
                }
            )
        balanced = ledger.reconcile(conn)

    tracer.end_run(
        root_trace,
        outputs={
            "is_balanced": balanced,
            "llm_calls": llm_calls,
            "fallback_count": fallback_count,
            "event_count": len(transcript),
        },
    )

    return {
        "run_id": run_id,
        "provider": provider,
        "model": model_desc.to_dict(),
        "rounds": rounds,
        "agent_count": agent_count,
        "llm_calls": llm_calls,
        "fallback_count": fallback_count,
        "is_balanced": balanced,
        "langsmith": tracer.summary(),
        "agents": agents_out,
        "transcript": transcript,
    }
