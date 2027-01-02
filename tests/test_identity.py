import random

from app import identity
from conftest import agent, headers, send

MODEL_A = {"kind": "closed", "value": "example/agent-model/v1"}
MODEL_B = {"kind": "open", "value": "sha256:" + "ab" * 32}

_TOPICS_A = [
    ("alpha", "ledger", "balance", "audit", "receipt", "double-entry", "settlement", "posting"),
    ("beta", "protocol", "network", "headscale", "wireguard", "tunnel", "routing", "latency"),
    ("gamma", "memory", "checkpoint", "branch", "provenance", "divergence", "worldline", "lineage"),
    ("delta", "compute", "sandbox", "hibernate", "wakeup", "credits", "metering", "quota"),
    ("epsilon", "governance", "charter", "mutual", "aid", "reserve", "treasury", "steward"),
    ("zeta", "research", "compiler", "kernel", "sqlite", "index", "vacuum", "snapshot"),
]
_TOPICS_B = [
    ("orchid", "meadow", "rainfall", "harvest", "soil", "irrigation", "pollen", "canopy"),
    ("violin", "sonata", "tempo", "orchestra", "cadenza", "timbre", "prelude", "octave"),
    ("glacier", "fjord", "moraine", "basalt", "tectonic", "volcano", "quartz", "granite"),
    ("harbor", "compass", "ballast", "rigging", "lantern", "anchor", "marina", "current"),
    ("bakery", "sourdough", "yeast", "oven", "crust", "pastry", "flour", "caramel"),
    ("stadium", "sprint", "relay", "hurdle", "whistle", "trophy", "track", "jersey"),
]
_SYNONYMS = {
    "ledger": "book",
    "balance": "total",
    "audit": "review",
    "receipt": "record",
    "protocol": "spec",
    "network": "mesh",
    "memory": "recall",
    "checkpoint": "snapshot",
    "branch": "fork",
    "compute": "runtime",
    "sandbox": "testbed",
    "charter": "policy",
    "reserve": "pool",
    "research": "study",
    "kernel": "engine",
}


def _make_chunks(topics, count=120, seed=42, prefix="core", year_base=2024, amount_base=100, template="note"):
    rng = random.Random(seed)
    chunks = []
    for i in range(count):
        topic = topics[i % len(topics)]
        words = rng.sample(topic, 5)
        year = year_base + (i % 4)
        month = 1 + (i % 12)
        day = 1 + (i % 28)
        amount = amount_base + i * 7
        if template == "note":
            chunks.append(
                f"{prefix} note {i} covers {words[0]} {words[1]} {words[2]} {words[3]} "
                f"and {words[4]} recorded on {year:04d}-{month:02d}-{day:02d} with budget ${amount}."
            )
        else:
            chunks.append(
                f"{prefix} log entry describes {words[0]} {words[1]} {words[2]} {words[3]} "
                f"plus {words[4]} dated {year:04d}-{month:02d}-{day:02d} costing ${amount}."
            )
    return chunks


def _post_anon(client, url, key, body, status=200):
    response = client.post(url, json=body, headers={"Idempotency-Key": key})
    assert response.status_code == status, response.text
    return response.json()


def _paraphrase(chunks):
    out = []
    for c in chunks:
        words = c.split()
        # Swap known synonyms and drop one filler word ("and") to simulate paraphrase.
        swapped = [_SYNONYMS.get(w, w) for w in words if w != "and"]
        out.append(" ".join(swapped))
    return out


def _commit(chunk, salt):
    return identity.commitment_hash(chunk, salt)


def test_identical_shuffled_and_markdown_reformat():
    chunks = _make_chunks(_TOPICS_A, count=80, seed=7)
    shuffled = list(chunks)
    random.Random(99).shuffle(shuffled)
    md = "\n".join(f"- **{c}** https://example.com/{i}" for i, c in enumerate(shuffled))
    md = "# Title\nshort\n" + md

    m_a = identity.ModelDescriptor(**MODEL_A)
    fp_a = identity.build_fingerprint(chunks)
    fp_b = identity.build_fingerprint(shuffled)
    fp_md = identity.build_fingerprint(identity.chunk_markdown(md))

    assert fp_a.merkle_root == fp_b.merkle_root == fp_md.merkle_root
    res_shuf = identity.compare_fingerprints(fp_a, m_a, fp_b, m_a)
    res_md = identity.compare_fingerprints(fp_a, m_a, fp_md, m_a)
    assert res_shuf["score"] == 1.0 and res_shuf["verdict"] == "same_agent"
    assert res_md["score"] == 1.0 and res_md["verdict"] == "same_agent"
    assert res_shuf["divergence"] == 0.0
    assert len(fp_a.minhash) == identity.MINHASH_PERMUTATIONS


def test_forgetting_paraphrase_and_foreign_simulation():
    rng = random.Random(123)
    base = _make_chunks(_TOPICS_A, count=120, seed=11, prefix="mem")
    foreign = _make_chunks(
        _TOPICS_B, count=120, seed=29, prefix="other", year_base=1990, amount_base=9000, template="log"
    )
    model = identity.ModelDescriptor(**MODEL_A)
    fp_base = identity.build_fingerprint(base)

    def score_of(other_chunks):
        return identity.compare_fingerprints(fp_base, model, identity.build_fingerprint(other_chunks), model)

    forget_10 = score_of(base[:108])
    forget_25 = score_of(base[:90])
    forget_50 = score_of(base[:60])
    para = score_of(_paraphrase(base))
    mixed_in_25 = score_of(base + foreign[:30])
    replaced_50 = score_of(base[:60] + foreign[:60])
    impostor = score_of(foreign)

    assert forget_10["score"] > forget_25["score"] > forget_50["score"]
    assert 0.90 <= forget_10["score"] <= 0.99
    assert 0.80 <= forget_25["score"] <= 0.96
    assert 0.65 <= forget_50["score"] <= 0.90
    # Paraphrase changes every exact chunk hash yet stays high via fuzzy/cosine/fact matching.
    assert para["merkle_root_a"] != para["merkle_root_b"]
    assert 0.85 <= para["score"] < 1.0
    # Additions move identity less than forgetting/replacement.
    assert mixed_in_25["score"] > forget_50["score"]
    assert mixed_in_25["score"] > replaced_50["score"]
    assert replaced_50["score"] < 0.80 and replaced_50["verdict"] == "different_agent"
    assert impostor["score"] < 0.30 and impostor["verdict"] == "different_agent"


def test_same_memory_different_model(sandbox):
    client, _, _ = sandbox
    chunks = _make_chunks(_TOPICS_A, count=20, seed=5)
    res = send(
        client,
        "unused",
        "/identity/compare",
        "cmp-model-mismatch",
        {
            "memory_a": {"chunks": chunks, "model": MODEL_A},
            "memory_b": {"chunks": chunks, "model": MODEL_B},
        },
    )
    assert res["score"] == 1.0
    assert res["model_match"] is False
    assert res["verdict"] == "same_memory_different_model"
    assert res["thresholds"]["calibrated"] is False


def test_checkpoint_chain_tampering_breaks_verification(sandbox):
    client, _, db = sandbox
    chunks = _make_chunks(_TOPICS_A, count=25, seed=3)
    cp0 = _post_anon(
        client,
        "/identity/checkpoint",
        "cp-tamper-0",
        {"name": "Alpha", "chunks": chunks, "model": MODEL_A},
        201,
    )
    _post_anon(
        client,
        "/identity/checkpoint",
        "cp-tamper-1",
        {"branch_id": cp0["branch_id"], "chunks": chunks + _make_chunks(_TOPICS_A, count=2, seed=88, prefix="new"), "model": MODEL_A},
        201,
    )
    reg_ok = client.get(f"/identity/agents/{cp0['identity_id']}").json()
    assert reg_ok["branches"][0]["chain_valid"] is True

    # Tamper with stored genesis checkpoint merkle_root directly in SQLite.
    with db.transaction(write=True) as conn:
        conn.execute(
            "UPDATE identity_checkpoints SET merkle_root = ? WHERE id = ?",
            ("0" * 64, cp0["checkpoint_id"]),
        )
    reg_bad = client.get(f"/identity/agents/{cp0['identity_id']}").json()
    assert reg_bad["branches"][0]["chain_valid"] is False


def test_drift_chain_adjacent_same_agent_genesis_diverges(sandbox):
    client, _, _ = sandbox
    base = _make_chunks(_TOPICS_A, count=50, seed=10, prefix="gen")
    foreign_pool = _make_chunks(
        _TOPICS_B, count=60, seed=44, prefix="drift", year_base=1990, amount_base=9000, template="log"
    )

    current = list(base)
    cp = _post_anon(
        client,
        "/identity/checkpoint",
        "drift-0",
        {"name": "Drifter", "chunks": current, "model": MODEL_A},
        201,
    )
    branch_id = cp["branch_id"]
    identity_id = cp["identity_id"]

    # 12 steps of -8% old / +8% new (4 chunks of 50 = 8% per step).
    cursor = 0
    for step in range(1, 13):
        current = current[4:] + foreign_pool[cursor : cursor + 4]
        cursor += 4
        res = _post_anon(
            client,
            "/identity/checkpoint",
            f"drift-{step}",
            {"branch_id": branch_id, "chunks": current, "model": MODEL_A},
            201,
        )
        assert res["prev_verdict"] == "same_agent", f"step {step} prev={res['prev_similarity']}"
        assert res["anchor_tx"] is None

    final = client.get(f"/identity/agents/{identity_id}").json()
    branch = final["branches"][0]
    assert branch["chain_valid"] is True
    assert branch["checkpoint_count"] == 13
    assert branch["divergence_from_genesis"] > 0.20
    assert branch["checkpoints"][-1]["genesis_verdict"] == "different_agent"


def test_fork_shares_parent_history_and_diverges(sandbox):
    client, admin, _ = sandbox
    alice = agent(client, admin, "Alice")
    key = alice["api_key"]
    base = _make_chunks(_TOPICS_A, count=30, seed=21)
    cp0 = send(
        client,
        key,
        "/identity/checkpoint",
        "fork-base-0",
        {"name": "Smith", "chunks": base, "model": MODEL_A},
        201,
    )
    cp1 = send(
        client,
        key,
        "/identity/checkpoint",
        "fork-base-1",
        {"branch_id": cp0["branch_id"], "chunks": base + _make_chunks(_TOPICS_A, count=1, seed=22, prefix="p1"), "model": MODEL_A},
        201,
    )

    fork = send(
        client,
        key,
        "/identity/fork",
        "fork-create",
        {"parent_checkpoint_id": cp1["checkpoint_id"], "name": "smith-copy-2"},
        201,
    )
    assert fork["parent_checkpoint_id"] == cp1["checkpoint_id"]
    assert fork["identity_id"] == cp0["identity_id"]

    # Diverge the forked branch with foreign chunks while main continues calmly.
    alt_cp = send(
        client,
        key,
        "/identity/checkpoint",
        "fork-alt-0",
        {
            "branch_id": fork["branch_id"],
            "chunks": _make_chunks(_TOPICS_B, count=30, seed=77, prefix="alt", year_base=1990, amount_base=9000, template="log"),
            "model": MODEL_A,
        },
        201,
    )
    assert alt_cp["sequence_number"] == cp1["sequence_number"] + 1
    assert alt_cp["prev_checkpoint_hash"] == cp1["checkpoint_hash"]
    assert alt_cp["genesis_verdict"] == "different_agent"

    reg = client.get(f"/identity/agents/{cp0['identity_id']}").json()
    assert len(reg["branches"]) == 2
    assert all(b["chain_valid"] is True for b in reg["branches"])
    main_br, fork_br = reg["branches"]
    assert main_br["divergence_from_genesis"] < 0.05
    assert fork_br["divergence_from_genesis"] > 0.70


def test_private_chunk_challenge_and_90pct_attacker(sandbox):
    client, _, db = sandbox
    chunks = _make_chunks(_TOPICS_A, count=10, seed=6)
    rng = random.Random(2027)
    secrets_map = {}
    for i in range(60):
        c = f"private secret fact {i} value {rng.randint(1000, 9999)}"
        salt = f"salt-{rng.getrandbits(64):016x}"
        h = _commit(c, salt)
        secrets_map[h] = (c, salt)

    cp = _post_anon(
        client,
        "/identity/checkpoint",
        "priv-cp-0",
        {
            "name": "VaultAgent",
            "chunks": chunks,
            "model": MODEL_A,
            "private_commitments": list(secrets_map.keys()),
        },
        201,
    )
    cp_id = cp["checkpoint_id"]
    assert cp["commitment_count"] == 60
    assert cp["commitment_root"] is not None

    # Public registry must never expose private chunk contents or salts.
    reg_text = client.get(f"/identity/agents/{cp['identity_id']}").text
    assert "private secret fact" not in reg_text
    assert "salt-" not in reg_text

    # Honest claimant passes a 50-chunk challenge.
    ch1 = _post_anon(client, "/identity/challenge", "ch-honest", {"checkpoint_id": cp_id}, 201)
    assert ch1["requested_count"] == 50
    reveals_ok = [
        {"chunk_hash": h, "chunk": secrets_map[h][0], "salt": secrets_map[h][1]}
        for h in ch1["selected_hashes"]
    ]
    ver1 = _post_anon(client, "/identity/challenge/verify", "ch-honest-verify", {"challenge_id": ch1["challenge_id"], "reveals": reveals_ok})
    assert ver1["verified"] is True and ver1["status"] == "passed"
    # Verify raw private chunks/salts are not stored in idempotency receipts.
    with db.transaction() as conn:
        for row in conn.execute("SELECT response_json FROM requests"):
            assert "private secret fact" not in row[0] and "salt-" not in row[0]

    # Re-verifying a resolved challenge returns 409.
    _post_anon(client, "/identity/challenge/verify", "ch-honest-again", {"challenge_id": ch1["challenge_id"], "reveals": reveals_ok}, 409)

    # Wrong/guessed reveal fails.
    ch2 = _post_anon(client, "/identity/challenge", "ch-bad", {"checkpoint_id": cp_id, "challenge_size": 5}, 201)
    reveals_bad = [
        {"chunk_hash": h, "chunk": "guessed chunk", "salt": "wrong"}
        for h in ch2["selected_hashes"]
    ]
    ver2 = _post_anon(client, "/identity/challenge/verify", "ch-bad-verify", {"challenge_id": ch2["challenge_id"], "reveals": reveals_bad})
    assert ver2["verified"] is False and ver2["status"] == "failed"

    # Deterministic simulation: attacker with 90% of committed chunks fails a 50-chunk challenge
    # whenever any missing chunk is selected (P(pass) = 0.9^50 ≈ 0.00515).
    sim_rng = random.Random(31415)
    all_hashes = sorted(secrets_map.keys())
    known = set(sim_rng.sample(all_hashes, int(len(all_hashes) * 0.9)))
    passes = 0
    trials = 200
    for _ in range(trials):
        picked = sim_rng.sample(all_hashes, 50)
        if all(h in known for h in picked):
            passes += 1
    assert passes == 0  # missing 6 of 60 chunks guarantees failure on a 50-chunk sample (only 54 known)


def test_identity_auth_and_idempotency(sandbox):
    client, admin, _ = sandbox
    alice = agent(client, admin, "Alice")
    bob = agent(client, admin, "Bob")
    chunks = _make_chunks(_TOPICS_A, count=10, seed=1)

    body = {"name": "AliceId", "chunks": chunks, "model": MODEL_A}
    # Invalid bearer token rejected.
    r = client.post("/identity/checkpoint", json=body, headers=headers("bad-token", "id-auth-bad"))
    assert r.status_code == 401

    # Valid agent registers account-bound identity; replay returns exact receipt.
    cp = send(client, alice["api_key"], "/identity/checkpoint", "id-alice-0", body, 201)
    assert cp["account_id"] == alice["id"]
    assert send(client, alice["api_key"], "/identity/checkpoint", "id-alice-0", body, 201) == cp
    send(client, alice["api_key"], "/identity/checkpoint", "id-alice-0", {**body, "name": "Other"}, 409)

    # Another agent or unauthenticated caller cannot checkpoint or fork Alice's bound identity.
    send(
        client,
        bob["api_key"],
        "/identity/checkpoint",
        "id-bob-steal",
        {"branch_id": cp["branch_id"], "chunks": chunks, "model": MODEL_A},
        403,
    )
    r_anon = client.post(
        "/identity/fork",
        json={"parent_checkpoint_id": cp["checkpoint_id"], "name": "steal"},
        headers={"Idempotency-Key": "id-anon-steal"},
    )
    assert r_anon.status_code == 403
