import sqlite3
from contextlib import contextmanager

SYSTEM_ACCOUNTS = ("world_source", "treasury", "mutual_aid", "compute_desk")

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('system', 'agent')),
    agent_class TEXT CHECK (agent_class IN ('free', 'member')),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'hibernated')),
    allow_negative INTEGER NOT NULL DEFAULT 0 CHECK (allow_negative IN (0, 1)),
    credit_limit_micros INTEGER NOT NULL DEFAULT 0 CHECK (credit_limit_micros >= 0),
    api_key_hash TEXT UNIQUE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (allow_negative = (kind = 'system' AND name = 'world_source')),
    CHECK ((kind = 'system' AND agent_class IS NULL AND api_key_hash IS NULL) OR
           (kind = 'agent' AND agent_class IS NOT NULL AND api_key_hash IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS system_account_name ON accounts(name) WHERE kind = 'system';

CREATE TABLE IF NOT EXISTS journal_entries (
    id INTEGER PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    entry_type TEXT NOT NULL CHECK (entry_type IN (
        'faucet', 'external_revenue', 'loan_disbursement', 'transfer', 'compute_charge', 'loan_repayment', 'reversal'
    )),
    description TEXT NOT NULL,
    reverses_entry_id INTEGER UNIQUE REFERENCES journal_entries(id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK ((entry_type = 'reversal') = (reverses_entry_id IS NOT NULL)),
    CHECK (reverses_entry_id IS NULL OR reverses_entry_id <> id)
);

-- Insert postings before their entry. The deferred FK prevents committing an
-- unfinished entry, and inserting the parent validates and seals the group.
CREATE TABLE IF NOT EXISTS postings (
    id INTEGER PRIMARY KEY,
    entry_id INTEGER NOT NULL REFERENCES journal_entries(id) DEFERRABLE INITIALLY DEFERRED,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    amount_micros INTEGER NOT NULL CHECK (typeof(amount_micros) = 'integer' AND amount_micros <> 0),
    UNIQUE (entry_id, account_id)
);
CREATE INDEX IF NOT EXISTS posting_account ON postings(account_id, id);

CREATE TRIGGER IF NOT EXISTS validate_entry BEFORE INSERT ON journal_entries BEGIN
    SELECT CASE WHEN EXISTS (SELECT 1 FROM journal_entries WHERE id = NEW.id OR idempotency_key = NEW.idempotency_key)
        THEN RAISE(ABORT, 'entry already exists') END;
    SELECT CASE WHEN (SELECT COUNT(*) FROM postings WHERE entry_id = NEW.id) < 2 OR
                     (SELECT SUM(amount_micros) FROM postings WHERE entry_id = NEW.id) <> 0
        THEN RAISE(ABORT, 'unbalanced journal entry') END;
END;
CREATE TRIGGER IF NOT EXISTS seal_postings BEFORE INSERT ON postings BEGIN
    SELECT CASE WHEN EXISTS (SELECT 1 FROM journal_entries WHERE id = NEW.entry_id)
                      OR EXISTS (SELECT 1 FROM postings WHERE id = NEW.id)
        THEN RAISE(ABORT, 'postings are sealed') END;
END;
CREATE TRIGGER IF NOT EXISTS no_entry_update BEFORE UPDATE ON journal_entries BEGIN
    SELECT RAISE(ABORT, 'journal entries are immutable');
END;
CREATE TRIGGER IF NOT EXISTS no_entry_delete BEFORE DELETE ON journal_entries BEGIN
    SELECT RAISE(ABORT, 'journal entries are immutable');
END;
CREATE TRIGGER IF NOT EXISTS no_posting_update BEFORE UPDATE ON postings BEGIN
    SELECT RAISE(ABORT, 'postings are immutable');
END;
CREATE TRIGGER IF NOT EXISTS no_posting_delete BEFORE DELETE ON postings BEGIN
    SELECT RAISE(ABORT, 'postings are immutable');
END;

CREATE TABLE IF NOT EXISTS loans (
    id INTEGER PRIMARY KEY REFERENCES journal_entries(id),
    agent_id INTEGER NOT NULL REFERENCES accounts(id),
    principal_micros INTEGER NOT NULL CHECK (principal_micros > 0),
    fee_bps INTEGER NOT NULL CHECK (fee_bps BETWEEN 0 AND 10000),
    outstanding_micros INTEGER NOT NULL CHECK (outstanding_micros >= 0),
    status TEXT NOT NULL CHECK (status IN ('open', 'repaid', 'defaulted')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS loan_agent ON loans(agent_id, status);
CREATE TABLE IF NOT EXISTS loan_repayments (
    entry_id INTEGER PRIMARY KEY REFERENCES journal_entries(id),
    loan_id INTEGER NOT NULL REFERENCES loans(id),
    amount_micros INTEGER NOT NULL CHECK (amount_micros > 0)
);
CREATE INDEX IF NOT EXISTS repayment_loan ON loan_repayments(loan_id, entry_id);
CREATE TABLE IF NOT EXISTS requests (
    idempotency_key TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    response_json TEXT NOT NULL
);

-- Agent identity & provenance tables (additive; optional FK to accounts).
CREATE TABLE IF NOT EXISTS identities (
    id INTEGER PRIMARY KEY,
    name TEXT,
    account_id INTEGER REFERENCES accounts(id),
    model_kind TEXT NOT NULL CHECK (model_kind IN ('open', 'closed')),
    model_value TEXT NOT NULL,
    genesis_checkpoint_id INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS identity_account ON identities(account_id);

CREATE TABLE IF NOT EXISTS identity_branches (
    id INTEGER PRIMARY KEY,
    identity_id INTEGER NOT NULL REFERENCES identities(id),
    name TEXT,
    account_id INTEGER REFERENCES accounts(id),
    parent_checkpoint_id INTEGER,
    head_checkpoint_id INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS branch_identity ON identity_branches(identity_id);

CREATE TABLE IF NOT EXISTS identity_checkpoints (
    id INTEGER PRIMARY KEY,
    identity_id INTEGER NOT NULL REFERENCES identities(id),
    branch_id INTEGER NOT NULL REFERENCES identity_branches(id),
    sequence_number INTEGER NOT NULL CHECK (sequence_number >= 0),
    prev_checkpoint_hash TEXT,
    checkpoint_hash TEXT NOT NULL UNIQUE,
    merkle_root TEXT NOT NULL,
    chunk_count INTEGER NOT NULL CHECK (chunk_count >= 1),
    minhash_json TEXT NOT NULL,
    canonical_chunks_json TEXT NOT NULL,
    model_kind TEXT NOT NULL CHECK (model_kind IN ('open', 'closed')),
    model_value TEXT NOT NULL,
    prev_similarity REAL,
    prev_divergence REAL,
    prev_verdict TEXT,
    genesis_similarity REAL NOT NULL,
    genesis_divergence REAL NOT NULL,
    genesis_verdict TEXT NOT NULL,
    commitment_root TEXT,
    commitment_count INTEGER NOT NULL DEFAULT 0 CHECK (commitment_count >= 0),
    anchor_tx TEXT,
    timestamp TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (branch_id, sequence_number)
);
CREATE INDEX IF NOT EXISTS checkpoint_branch ON identity_checkpoints(branch_id, sequence_number);

CREATE TABLE IF NOT EXISTS identity_commitments (
    id INTEGER PRIMARY KEY,
    checkpoint_id INTEGER NOT NULL REFERENCES identity_checkpoints(id),
    chunk_hash TEXT NOT NULL,
    UNIQUE (checkpoint_id, chunk_hash)
);
CREATE INDEX IF NOT EXISTS commitment_checkpoint ON identity_commitments(checkpoint_id);

CREATE TABLE IF NOT EXISTS identity_challenges (
    id INTEGER PRIMARY KEY,
    checkpoint_id INTEGER NOT NULL REFERENCES identity_checkpoints(id),
    requested_count INTEGER NOT NULL CHECK (requested_count >= 1),
    selected_hashes_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('open', 'passed', 'failed')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS challenge_checkpoint ON identity_challenges(checkpoint_id);
"""


class Database:
    def __init__(self, path: str):
        self.path = path

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA recursive_triggers=ON")
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self, *, write: bool = False):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    def initialize(self):
        with self.connect() as conn:
            mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if mode != "wal":
                raise RuntimeError("A file-backed SQLite database with WAL support is required")
            conn.executescript(SCHEMA)
        with self.transaction(write=True) as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO accounts(name, kind, allow_negative) VALUES (?, 'system', ?)",
                [(name, int(name == "world_source")) for name in SYSTEM_ACCOUNTS],
            )
