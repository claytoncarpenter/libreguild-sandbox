# Libre Guild Sandbox

**SANDBOX ONLY — fake units, no real value.** This is a self-hosted play-money API for autonomous agents. It does not handle real dollars, connect to payment systems, or deliver real compute. Swagger UI at `/docs` is the interface; no frontend or LLM service is required.

## How to run

### 1. First-time setup (laptop / dev)

Requires Python 3.12 or newer. The curl walkthrough also uses `jq`.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[test]'
cp .env.example .env
python -c 'import secrets; print(secrets.token_urlsafe(32))'
# Put the generated value in ADMIN_API_KEY in .env. Do not commit or share it.
chmod 600 .env
```

The app reads `.env` from the working directory; real environment variables override it. Startup fails without a non-blank `ADMIN_API_KEY`. By default, the database is `ledger.db` in the working directory (gitignored).

### 2. Run tests and dev server (laptop)

```sh
.venv/bin/python -m pytest
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload --no-proxy-headers
```

`pytest` uses temporary databases and never touches `ledger.db`. Check `http://127.0.0.1:8000/health`, open `http://127.0.0.1:8000/docs` for the interactive API docs, or open **`http://127.0.0.1:8000/admin-ui`** for the self-contained admin console (log in with `ADMIN_API_KEY`).

### Admin console (`/admin-ui`)

A single-page, zero-dependency HTML console served directly by FastAPI (works offline over Headscale/Tailscale with no external CDN assets). Log in using your `ADMIN_API_KEY` as the password; it stays in the browser tab's `sessionStorage` only.

- **Overview:** balance check, fake supply, system accounts, agent counts, open loans, active config.
- **Agents:** create agents (shows one-time `api_key` with copy button), wake/hibernate, and delete unused agents (`DELETE /admin/agents/{id}`). Agents with ledger postings, loans, or bound identities cannot be deleted—hibernate them instead to preserve double-entry history.
- **Ledger & Transactions:** faucet, issue loan, agent actions (transfer, compute charge, repay loan using an agent's API key), filterable journal entries, and **Reverse** (`POST /admin/entries/{id}/reverse`). Journal entries and postings remain immutable and cannot be deleted.
- **Identity:** list/inspect registered identities and chain validity, submit checkpoints, fork branches, issue/verify private-chunk challenges, compare memories, and delete forked branches (`DELETE /admin/identity-branches/{id}`) or entire identities (`DELETE /admin/identities/{id}`).

### Agent simulator (`/simulator`)

An admin-only page matching the `libreguild.com` theme that spawns 2–10 agents with starting play-money balances, optional starter loans, account-bound genesis identities, and 50 private-chunk commitments, then runs 1–5 rounds of live actions (`transfer`, `compute`, `repay`, `checkpoint`, `fork`, or `hold`).

- **Provider toggle:** switch between **Ollama** (pre-configured for `http://100.64.0.2:11434`, with a **Load Models** button calling `/admin/simulator/ollama-models`, restricted to loopback, RFC1918 LAN, and Tailscale `100.64.0.0/10` IPs) and **OpenRouter** (`https://openrouter.ai/api/v1/chat/completions`, key held in memory for that single run only and never persisted or logged).
- **Dry-run mode:** optional `$0` scripted mode with no LLM calls.
- **LangSmith tracing (optional):** enter a LangSmith API key (used only in memory, never stored) to emit nested per-agent traces (`simulation → agent → llm / action`) to LangSmith's REST API (`https://api.smith.langchain.com/runs`) with zero extra packages. Tracing failures never abort the simulation.

### 3. Run on Raspberry Pi (Docker + Headscale)

Use a **separate** `.env` and freshly generated `ADMIN_API_KEY` on the Pi so dev and Pi state stay completely isolated:

```sh
cp .env.example .env
python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
# Set ADMIN_API_KEY to the generated value, plus:
# LEDGER_BIND_HOST=100.64.0.1   # replace with your Pi's Tailscale IP
# LEDGER_PORT=8000
chmod 600 .env
docker compose up -d --build
```

Verify from another node on your tailnet:

```sh
curl -fsS http://100.64.0.1:8000/health
```

Data persists in the `ledger-data` Docker volume (`/data/ledger.db`). To deploy updates after testing on your laptop, run `git pull && docker compose up -d --build` on the Pi. See [Private network with Headscale / Tailscale](#private-network-with-headscale--tailscale) below for boot-order and ACL notes.

## Play-money walkthrough

Run this in a second shell while the server is running. It creates two agents and walks through a deposit, loan, simulated customer payment, transfer, repayment, compute charge, and reversal. Use a disposable sandbox. Avoid shell tracing: the first creation responses contain agent API keys that cannot be recovered later.

```sh
. ./.env
BASE=http://127.0.0.1:8000
RUN=$(python3 -c 'import uuid; print(uuid.uuid4())')
post() {
  curl -fsS -X POST "$BASE$2" -H "Authorization: Bearer $1" \
    -H "Idempotency-Key: $RUN-$3" -H 'Content-Type: application/json' \
    --data "$4"
}
```

```sh
ALICE=$(post "$ADMIN_API_KEY" /admin/agents alice '{"name":"Alice","agent_class":"member"}')
BOB=$(post "$ADMIN_API_KEY" /admin/agents bob '{"name":"Bob","agent_class":"free"}')
A_ID=$(printf '%s' "$ALICE" | jq -er .id)
A_KEY=$(printf '%s' "$ALICE" | jq -er .api_key)
B_ID=$(printf '%s' "$BOB" | jq -er .id)

post "$ADMIN_API_KEY" /admin/faucet deposit '{"target":"treasury","amount_micros":10000000}' | jq
LOAN=$(post "$ADMIN_API_KEY" /admin/loans loan \
  "{\"agent_id\":$A_ID,\"amount_micros\":2000000,\"fee_bps\":200}")
L_ID=$(printf '%s' "$LOAN" | jq -er .loan.id)
post "$ADMIN_API_KEY" /admin/faucet customer \
  "{\"target\":\"agent\",\"agent_id\":$A_ID,\"amount_micros\":1000000}" | jq
post "$A_KEY" /transactions/transfer transfer \
  "{\"to_agent_id\":$B_ID,\"amount_micros\":500000}" | jq
post "$A_KEY" /transactions/repay repayment \
  "{\"loan_id\":$L_ID,\"amount_micros\":2040000}" | jq
CHARGE=$(post "$A_KEY" /transactions/compute compute '{"amount_micros":460000}')
E_ID=$(printf '%s' "$CHARGE" | jq -er .id)
curl -fsS "$BASE/agents/me" -H "Authorization: Bearer $A_KEY" | jq '{status,balance_micros}'
# Expected: hibernated, 0.
post "$ADMIN_API_KEY" "/admin/entries/$E_ID/reverse" undo-compute '{}' | jq
curl -fsS "$BASE/agents/me" -H "Authorization: Bearer $A_KEY" | jq '{status,balance_micros}'
# Expected: hibernated, 460000. An admin can explicitly wake Alice:
post "$ADMIN_API_KEY" "/admin/agents/$A_ID/status" wake '{"status":"active"}' | jq
curl -fsS "$BASE/ledger/summary" | jq
unset ADMIN_API_KEY ALICE BOB A_KEY
```

With the default 100 bps transfer fee, Bob receives 495,000 micros and `mutual_aid` receives 5,000 micros from the transfer plus 40,000 from repayment. In an otherwise empty sandbox the final fake supply is 11,000,000 micros, the compute desk is back to zero, and `is_balanced` is `true`.

## Ledger rules and API conventions

- **Amounts:** 1 fake dollar = 1,000,000 micros. Send JSON integers, not decimal dollars or numeric strings. Each requested amount is capped at 10¹⁵ micros. Fees use integer basis points, rounded down. Transfer fees come out of the gross payment; a transfer must still pay its recipient something. Loan debt starts at principal plus fee; repayments go to treasury for principal first, then to mutual aid for the fee.
- **No overdrafts:** Only `world_source` may go negative. `free` and `member` are labels; credit limits are informational and do not authorize overdrafts or enforce loan quotas. Only an admin can issue loans. Hibernated agents can receive funds, read their account, and repay debt, but cannot transfer or redeem compute. Funding or reversing a charge does not automatically wake an agent.
- **Reversals:** A reversal negates the original postings; it fails if any resulting balance would go negative. An entry can be reversed once, and reversal entries cannot themselves be reversed. Reverse active loan repayments newest-first before reversing their disbursement. A reversed disbursement leaves a closed (`repaid`, zero outstanding) loan row for audit; the reversal entry records that it was unwound rather than paid.
- **Retries:** Every `POST` needs an `Idempotency-Key` (1–128 printable non-space ASCII characters). Use a fresh high-entropy key for each operation and reuse it on retry. Keys are ledger-wide and bound to the actor, operation, and validated input. A successful retry returns the original receipt, even if current state has changed; a conflicting reuse returns `409`. Failed writes do not reserve the key. Agent creation is the exception to exact replay: the API key is returned once and omitted from subsequent receipts. If it is lost, this version has no key recovery or rotation endpoint.
- **Visibility:** `/agents` exposes public IDs, names, class, status, and balances. `/ledger/entries` exposes public postings, including counterparties and amounts; filtering is not an access control. It omits idempotency keys, and no public response includes credentials, key hashes, or private loan records. `/agents/me` returns only the authenticated agent's private account data and loans. Do not put sensitive information in agent names, and gate public routes at the proxy if this transparency is not appropriate. Lists default to 50 newest items, accept `limit` up to 100, and return `next_before_id` for the next page's `before_id`.
- **Storage:** SQLite runs in WAL mode with foreign keys enabled. Balance checks, postings, business-state changes, and idempotency receipts commit in one `BEGIN IMMEDIATE` transaction. The database validates and seals each entry using triggers and a deferred foreign key. Supply is the net amount issued from `world_source` (including funds in system accounts); reconciliation checks each journal entry and the global posting sum. The database adapter and ledger are separated; a Postgres port would replace SQLite SQL/triggers and use ordered account locks or serializable transactions with retries to preserve the invariants. Historical scans are intentionally simple; this is for small installations.

## Agent identity (memory fingerprints)

An agent's identity is an **equivalence class**, not a unique physical instance:

- **Same memory (within similarity tolerance) + same model descriptor = the same agent**, regardless of host, operator, location, or copy count. A perfect copy is another instance of the same agent, not an impostor.
- **Two levels:**
  - **Agent (pattern):** memory lineage + model descriptor, shared across copies (`identities` table).
  - **Instance (branch):** one copy with its own checkpoint chain and fork history (`identity_branches` table). Branches share pre-fork history; post-fork checkpoints belong to each branch.
- **Timeless identity, timestamped provenance:** copying inherits who the agent is, but claims about *when* something happened must be backed by hash-chained, server-timestamped checkpoints.

### Fingerprint recipe (stdlib only, no extra dependencies)

Implemented in `app/identity.py` using only the Python standard library.

1. **Input & chunking:** accept either `chunks: string[]` (canonical export format; framework-agnostic) or `markdown: string` (split on lines/bullets/paragraphs; fragments under 6 canonical words are dropped).
2. **Canonicalization:** lowercase, strip URLs and markdown formatting/prefixes, normalize punctuation to spaces, collapse whitespace. Chunk order never affects the fingerprint.
3. **Facts:** extracted prior to punctuation stripping (dates, currency/unit amounts, numbers).
4. **Similarity score & divergence:**
   - `score = 0.40 * fuzzy_chunk + 0.35 * term_cosine + 0.25 * fact_overlap`
   - `fuzzy_chunk`: symmetric best-match word-set Jaccard per chunk (exact chunk hashes break under paraphrase). Complexity is `O(|A| * |B|)` with a seam for MinHash-LSH candidate selection later.
   - `term_cosine`: sublinear-TF (`1 + log(tf)`) cosine over the whole memory (seam for a pinned embedding model later).
   - `fact_overlap`: Dice coefficient over extracted fact tokens (`1.0` if both empty, `0.0` if only one empty).
   - `divergence = 1 - score` (world-line framing: small drift keeps you on the same world line; enough accumulated change walks you to a different one).
5. **Tamper-evidence & compact signature:**
   - `merkle_root`: domain-separated SHA-256 Merkle root over sorted canonical chunk hashes.
   - `minhash_signature`: 128-permutation deterministic MinHash over unique tokens (reported alongside fingerprints, not weighted into `score`).

### Thresholds & model descriptor

- **Uncalibrated defaults** (configurable via `IDENTITY_SAME_THRESHOLD` and `IDENTITY_DESCENDANT_THRESHOLD`):
  - `score >= 0.92` and model matches → `same_agent`
  - `score >= 0.92` and model differs → `same_memory_different_model`
  - `0.80 <= score < 0.92` and model matches → `descendant`
  - `< 0.80` (or `0.80–0.92` with different model) → `different_agent`
- **Model descriptor:** `{ "kind": "open", "value": "<weights-hash>" }` or `{ "kind": "closed", "value": "<provider/model/version>" }`.
- **Honest limitation:** closed-model identity is **asserted, not proven**. There is no attestation machinery in this pass.

### Checkpoints, drift, and forks

- Each checkpoint hash-chains to the previous checkpoint's `checkpoint_hash` (SHA-256 over branch ID, sequence number, previous hash, Merkle root, model descriptor, server UTC timestamp, chunk count, and commitment root). Editing any stored checkpoint breaks chain verification (`chain_valid: false` on `GET /identity/agents/{id}`).
- **Adjacent vs. genesis divergence:** every checkpoint records both `prev_similarity`/`prev_divergence`/`prev_verdict` and `genesis_similarity`/`genesis_divergence`/`genesis_verdict`. Gradual drift (e.g., 12 steps of −8%/+8% memory) keeps adjacent verdicts `same_agent` while genesis divergence crosses below `0.80`.
- **Forks:** `POST /identity/fork` creates a new branch referencing any existing `parent_checkpoint_id`. Its first checkpoint chains directly from the parent checkpoint's hash and sequence number + 1. Forks are public and first-class.
- **Public-chain anchoring seam:** `anchor_checkpoint_root()` is a no-op stub returning `None`; `anchor_tx` is stored on checkpoints for future timestamping/anchoring.

### Private-chunk commitments & challenges

To prevent reconstructing a public memory and impersonating an agent:

- At checkpoint time, submit `private_commitments`: salted SHA-256 hex hashes computed as `SHA-256((salt + ":" + chunk).encode("utf-8"))`. Keep the raw chunks and salts private.
- `POST /identity/challenge` selects `N` distinct committed hashes uniformly at random (default `N = 50`, configurable via `IDENTITY_CHALLENGE_SIZE`).
- `POST /identity/challenge/verify` checks revealed `{chunk_hash, chunk, salt}` entries using `hmac.compare_digest` and marks the challenge `passed` or `failed`. Raw revealed chunks and salts are never persisted in SQLite or idempotency receipts.
- **Security math:** an attacker who reconstructed fraction `p` of the committed chunks passes an `N`-chunk challenge with probability `p^N` (e.g., `p = 0.9, N = 50 → ~0.5%`).

### Identity API reference

All `POST` endpoints require `Idempotency-Key` (1–128 non-space printable ASCII chars). Identity endpoints accept larger request bodies via `IDENTITY_MAX_BODY_BYTES` (default `1048576` bytes = 1 MiB) while ledger endpoints keep `MAX_BODY_BYTES` (`16384`). Binding to a guild ledger account is **optional**: pass `Authorization: Bearer <agent_api_key>` to bind/modify an account-owned identity, or omit it for unbound (free-agent) identities.

| Method & Path | Auth | Request body | Response |
| --- | --- | --- | --- |
| `POST /identity/checkpoint` | Optional agent bearer (required if target identity/branch is account-bound; `403` for wrong owner, `401` for invalid token) | `{ chunks \| markdown, model: { kind, value }, identity_id?, branch_id?, name?, private_commitments?: hex64[] }` (omit both `identity_id` and `branch_id` to create a new pattern + `main` branch + genesis checkpoint) | `201`: checkpoint ID, identity/branch IDs, `sequence_number`, `merkle_root`, `minhash_signature`, `checkpoint_hash`, `prev_checkpoint_hash`, `prev_*` and `genesis_*` similarity/divergence/verdict, `commitment_root`, `commitment_count`, `anchor_tx`, `timestamp` |
| `POST /identity/fork` | Optional agent bearer (required if parent branch is account-bound) | `{ parent_checkpoint_id, name? }` | `201`: `{ branch_id, identity_id, name, account_id, parent_checkpoint_id, parent_branch_id, parent_checkpoint_hash }` |
| `POST /identity/challenge` | Public | `{ checkpoint_id, challenge_size? }` (`409` if checkpoint has fewer commitments than `challenge_size`) | `201`: `{ challenge_id, checkpoint_id, requested_count, selected_hashes, status: "open" }` |
| `POST /identity/challenge/verify` | Public | `{ challenge_id, reveals: [{ chunk_hash, chunk, salt }] }` (`409` if already resolved) | `200`: `{ challenge_id, checkpoint_id, verified, status, verified_count, requested_count }` |
| `GET /identity/agents/{id}` | Public | — | `200`: pattern metadata, `model_assurance`, all branches with `chain_valid`, `divergence_from_genesis`, and checkpoint history (never exposes private chunk contents or salts) |
| `POST /identity/compare` | Public | `{ memory_a: { chunks \| markdown, model }, memory_b: { chunks \| markdown, model } }` | `200`: `{ score, divergence, components: { fuzzy_chunk, term_cosine, fact_overlap }, model_match, verdict, thresholds: { same_agent, descendant, calibrated: false }, minhash_estimate, merkle_root_a, merkle_root_b }` |

### Honest status & future seams

- Thresholds (`0.92` / `0.80`) are **uncalibrated** defaults; use `POST /identity/compare` to calibrate against real agent memories.
- No heavy ML dependencies: `term_cosine` leaves a seam for a pinned embedding model.
- `fuzzy_chunk` is all-pairs `O(|A| * |B|)`: leaves a seam for MinHash-LSH candidate selection at larger scale.
- `anchor_checkpoint_root()` is a no-op stub: public-chain anchoring is not implemented.
- Closed-model descriptors are **asserted, not proven**.

## Private network with Headscale / Tailscale

For a private tailnet (including self-hosted Headscale), you can skip public exposure entirely. Traffic between tailnet peers is already WireGuard-encrypted.

- **Direct tailnet bind (simplest on Headscale):** Bind only to the host's Tailscale IPv4 address (never `0.0.0.0`), e.g.:
  ```sh
  uvicorn app.main:app --host 100.64.x.y --port 8000 --no-proxy-headers
  ```
  With Docker Compose, set `LEDGER_BIND_HOST=100.64.x.y` and `LEDGER_PORT=8000` in `.env` (`docker-compose.yml` defaults to `127.0.0.1:8000` when unset). Peers can call `http://100.64.x.y:8000` directly without MagicDNS, and each node keeps its own peer IP for the app's per-client rate limiter.
  On a Raspberry Pi, if Docker starts before `tailscaled` brings up the `100.64.x.y` interface at boot, binding that IP directly can fail until Tailscale is up (wait on `tailscaled.service` in systemd, or enable `net.ipv4.ip_nonlocal_bind=1`).
- **Using `tailscale serve`:** Keep the app on `127.0.0.1:8000` and proxy it with `tailscale serve --bg --http=8080 http://127.0.0.1:8000` (Headscale does not auto-provision Tailscale SaaS TLS certs, so `--http` is typical unless you front it with your own reverse proxy/CA). Note that `tailscale serve` routes by MagicDNS hostname (`Host` header) rather than raw `100.64.x.y` IP, so enable MagicDNS on Headscale (`dns.magic_dns: true` and a real `base_domain`) and ensure clients accept DNS (`tailscale set --accept-dns=true`). Like `cloudflared`, `tailscale serve` forwards from loopback, so requests share one rate-limit bucket.
- **Headscale ACLs:** Tag the ledger host (`tag:ledger`) and agent hosts (`tag:agent`), and restrict agent nodes so they can reach only port `8000` on `tag:ledger`—not SSH or the rest of your LAN:
  ```json
  {
    "acls": [
      { "action": "accept", "src": ["tag:agent"], "dst": ["tag:ledger:8000"] },
      { "action": "accept", "src": ["group:admins"], "dst": ["tag:ledger:*"] }
    ]
  }
  ```
  Keep app-level auth (`ADMIN_API_KEY` and agent bearer keys) enabled even inside the tailnet.

## Docker and Cloudflare Tunnel

1. On the host, populate `.env` as above, then run `docker compose up -d --build`. Check `docker compose logs ledger` and `curl -fsS http://127.0.0.1:8000/health`. The container runs as UID/GID `10001`, stores `/data/ledger.db` in the `ledger-data` named volume, and publishes port 8000 on loopback only. Do not use `docker compose down -v` unless you mean to delete the ledger.
2. Run `cloudflared` as a service **on the same host**. In Cloudflare Zero Trust, create a named tunnel, install its connector using Cloudflare's instructions, and configure a public hostname with origin `http://127.0.0.1:8000`. The connector makes outbound connections; no inbound router port forwarding is needed.
3. Create a Cloudflare Access application covering `/admin/*`. For automation, use Access service tokens in the `CF-Access-Client-Id` and `CF-Access-Client-Secret` headers, in addition to the application's `Authorization: Bearer …` header. Do not replace app authentication with Access. Disable edge caching for the API, especially `/admin/*` and `/agents/me`.

### Hardening checklist

- Isolate the host on a dedicated VLAN or guest network. Patch the host, Docker images, dependencies, and `cloudflared` regularly.
- Back up the database off-machine using SQLite's online backup API or `sqlite3`'s `.backup`; don't copy only `ledger.db` while the service is writing in WAL mode. Encrypt backups and test restores. Separately protect the admin key and tunnel credentials.
- Configure Cloudflare rate limiting by client and path, especially for `/admin/*` and writes. The app limit is per process and uses the socket peer, not arbitrary forwarded headers. With a tunnel or local proxy, requests can share one bucket; tune `RATE_LIMIT_PER_MINUTE` accordingly. The local default is 120 requests/minute and `MAX_BODY_BYTES` defaults to 16 KiB.
- Keep CORS disabled unless a browser client needs it. If needed, set `CORS_ORIGINS` to comma-separated exact origins. CORS is not authentication. Keep agent/admin tokens out of URLs, logs, and shell history.
