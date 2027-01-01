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

`pytest` uses temporary databases and never touches `ledger.db`. Check `http://127.0.0.1:8000/health` and open `http://127.0.0.1:8000/docs` for the interactive API docs.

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
