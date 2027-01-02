"""Agent identity, checkpoint provenance, forks, and private-chunk challenges."""

import json
import secrets
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request

from app import identity, ledger
from app.auth import Credentials, DB, IdempotencyKey, key_hash, unauthorized
from app.schemas import (
    ChallengeRequest,
    ChallengeVerifyRequest,
    CheckpointRequest,
    CompareRequest,
    ForkRequest,
)

router = APIRouter(prefix="/identity", tags=["identity"])
PathID = Annotated[int, Path(gt=0, le=2**63 - 1)]


def optional_agent(db: DB, credentials: Credentials) -> int | None:
    """Authenticate an agent bearer token when provided; allow None for unbound identities."""
    if credentials is None:
        return None
    with db.connect() as conn:
        row = conn.execute(
            "SELECT id FROM accounts WHERE kind = 'agent' AND api_key_hash = ?",
            (key_hash(credentials.credentials),),
        ).fetchone()
    if row is None:
        raise unauthorized()
    return row["id"]


OptionalAgentID = Annotated[int | None, Depends(optional_agent)]


def _extract_chunks(chunks: list[str] | None, markdown: str | None) -> list[str]:
    if chunks is not None:
        return chunks
    extracted = identity.chunk_markdown(markdown or "")
    if not extracted:
        raise ledger.LedgerError(422, "Markdown document produced no usable memory chunks")
    return extracted


def _require_owner(bound_account_id: int | None, caller_agent_id: int | None) -> None:
    if bound_account_id is not None and bound_account_id != caller_agent_id:
        raise ledger.LedgerError(403, "Authenticated agent does not own this identity or branch")


def _public_checkpoint(row) -> dict:
    return {
        "id": row["id"],
        "identity_id": row["identity_id"],
        "branch_id": row["branch_id"],
        "sequence_number": row["sequence_number"],
        "prev_checkpoint_hash": row["prev_checkpoint_hash"],
        "checkpoint_hash": row["checkpoint_hash"],
        "merkle_root": row["merkle_root"],
        "chunk_count": row["chunk_count"],
        "minhash_signature": json.loads(row["minhash_json"]),
        "model": {"kind": row["model_kind"], "value": row["model_value"]},
        "prev_similarity": row["prev_similarity"],
        "prev_divergence": row["prev_divergence"],
        "prev_verdict": row["prev_verdict"],
        "genesis_similarity": row["genesis_similarity"],
        "genesis_divergence": row["genesis_divergence"],
        "genesis_verdict": row["genesis_verdict"],
        "commitment_root": row["commitment_root"],
        "commitment_count": row["commitment_count"],
        "anchor_tx": row["anchor_tx"],
        "timestamp": row["timestamp"],
    }


@router.post("/compare")
def compare(body: CompareRequest, key: IdempotencyKey, db: DB, request: Request):
    settings = request.app.state.settings

    def work(conn):
        fp_a = identity.build_fingerprint(_extract_chunks(body.memory_a.chunks, body.memory_a.markdown))
        fp_b = identity.build_fingerprint(_extract_chunks(body.memory_b.chunks, body.memory_b.markdown))
        if fp_a.chunk_count == 0 or fp_b.chunk_count == 0:
            raise ledger.LedgerError(422, "Both memories must contain at least one non-empty chunk")
        model_a = identity.ModelDescriptor(body.memory_a.model.kind, body.memory_a.model.value)
        model_b = identity.ModelDescriptor(body.memory_b.model.kind, body.memory_b.model.value)
        return identity.compare_fingerprints(
            fp_a,
            model_a,
            fp_b,
            model_b,
            same_threshold=settings.identity_same_threshold,
            descendant_threshold=settings.identity_descendant_threshold,
        )

    return ledger.mutate(db, key, "public", "identity_compare", body.model_dump(), work)


@router.post("/checkpoint", status_code=201)
def create_checkpoint(
    body: CheckpointRequest,
    key: IdempotencyKey,
    db: DB,
    request: Request,
    agent_id: OptionalAgentID,
):
    settings = request.app.state.settings
    actor = f"agent:{agent_id}" if agent_id is not None else "unbound"

    def work(conn):
        raw_chunks = _extract_chunks(body.chunks, body.markdown)
        fp = identity.build_fingerprint(raw_chunks)
        if fp.chunk_count == 0:
            raise ledger.LedgerError(422, "Memory must contain at least one non-empty chunk")
        model = identity.ModelDescriptor(body.model.kind, body.model.value)
        commitments = sorted({h.lower() for h in body.private_commitments})
        commit_root = identity.commitment_merkle_root(commitments)
        timestamp = identity.utc_now_iso()

        # Resolve target identity & branch.
        if body.branch_id is not None:
            branch = conn.execute(
                "SELECT * FROM identity_branches WHERE id = ?", (body.branch_id,)
            ).fetchone()
            if branch is None:
                raise ledger.LedgerError(404, "Branch not found")
            _require_owner(branch["account_id"], agent_id)
            identity_id = branch["identity_id"]
            branch_id = branch["id"]
            ident = conn.execute("SELECT * FROM identities WHERE id = ?", (identity_id,)).fetchone()
            prev_cp = (
                conn.execute("SELECT * FROM identity_checkpoints WHERE id = ?", (branch["head_checkpoint_id"],)).fetchone()
                if branch["head_checkpoint_id"] is not None
                else None
            )
            genesis_cp = (
                conn.execute("SELECT * FROM identity_checkpoints WHERE id = ?", (ident["genesis_checkpoint_id"],)).fetchone()
                if ident["genesis_checkpoint_id"] is not None
                else None
            )
        elif body.identity_id is not None:
            ident = conn.execute("SELECT * FROM identities WHERE id = ?", (body.identity_id,)).fetchone()
            if ident is None:
                raise ledger.LedgerError(404, "Identity not found")
            _require_owner(ident["account_id"], agent_id)
            branch = conn.execute(
                "SELECT * FROM identity_branches WHERE identity_id = ? AND parent_checkpoint_id IS NULL ORDER BY id LIMIT 1",
                (body.identity_id,),
            ).fetchone()
            identity_id = ident["id"]
            branch_id = branch["id"]
            prev_cp = (
                conn.execute("SELECT * FROM identity_checkpoints WHERE id = ?", (branch["head_checkpoint_id"],)).fetchone()
                if branch["head_checkpoint_id"] is not None
                else None
            )
            genesis_cp = (
                conn.execute("SELECT * FROM identity_checkpoints WHERE id = ?", (ident["genesis_checkpoint_id"],)).fetchone()
                if ident["genesis_checkpoint_id"] is not None
                else None
            )
        else:
            cur_id = conn.execute(
                """
                INSERT INTO identities(name, account_id, model_kind, model_value)
                VALUES (?, ?, ?, ?)
                """,
                (body.name, agent_id, model.kind, model.value),
            )
            identity_id = cur_id.lastrowid
            cur_br = conn.execute(
                """
                INSERT INTO identity_branches(identity_id, name, account_id)
                VALUES (?, ?, ?)
                """,
                (identity_id, "main", agent_id),
            )
            branch_id = cur_br.lastrowid
            prev_cp = None
            genesis_cp = None

        if prev_cp is None:
            seq = 0
            prev_hash = None
            prev_sim = prev_div = prev_verdict = None
        else:
            seq = prev_cp["sequence_number"] + 1
            prev_hash = prev_cp["checkpoint_hash"]
            prev_fp = identity.deserialize_fingerprint(
                prev_cp["canonical_chunks_json"], prev_cp["merkle_root"], prev_cp["minhash_json"]
            )
            prev_model = identity.ModelDescriptor(prev_cp["model_kind"], prev_cp["model_value"])
            prev_cmp = identity.compare_fingerprints(
                prev_fp,
                prev_model,
                fp,
                model,
                same_threshold=settings.identity_same_threshold,
                descendant_threshold=settings.identity_descendant_threshold,
            )
            prev_sim = prev_cmp["score"]
            prev_div = prev_cmp["divergence"]
            prev_verdict = prev_cmp["verdict"]

        if genesis_cp is None:
            gen_sim, gen_div, gen_verdict = 1.0, 0.0, "same_agent"
        else:
            gen_fp = identity.deserialize_fingerprint(
                genesis_cp["canonical_chunks_json"], genesis_cp["merkle_root"], genesis_cp["minhash_json"]
            )
            gen_model = identity.ModelDescriptor(genesis_cp["model_kind"], genesis_cp["model_value"])
            gen_cmp = identity.compare_fingerprints(
                gen_fp,
                gen_model,
                fp,
                model,
                same_threshold=settings.identity_same_threshold,
                descendant_threshold=settings.identity_descendant_threshold,
            )
            gen_sim = gen_cmp["score"]
            gen_div = gen_cmp["divergence"]
            gen_verdict = gen_cmp["verdict"]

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
        anchor_tx = identity.anchor_checkpoint_root(cp_hash, fp.merkle_root)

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
                identity_id,
                branch_id,
                seq,
                prev_hash,
                cp_hash,
                fp.merkle_root,
                fp.chunk_count,
                json.dumps(list(fp.minhash)),
                identity.serialize_fingerprint(fp),
                model.kind,
                model.value,
                prev_sim,
                prev_div,
                prev_verdict,
                gen_sim,
                gen_div,
                gen_verdict,
                commit_root,
                len(commitments),
                anchor_tx,
                timestamp,
            ),
        )
        checkpoint_id = cur_cp.lastrowid

        if commitments:
            conn.executemany(
                "INSERT INTO identity_commitments(checkpoint_id, chunk_hash) VALUES (?, ?)",
                [(checkpoint_id, h) for h in commitments],
            )
        conn.execute(
            "UPDATE identity_branches SET head_checkpoint_id = ? WHERE id = ?",
            (checkpoint_id, branch_id),
        )
        if genesis_cp is None:
            conn.execute(
                "UPDATE identities SET genesis_checkpoint_id = ? WHERE id = ?",
                (checkpoint_id, identity_id),
            )

        row = conn.execute("SELECT * FROM identity_checkpoints WHERE id = ?", (checkpoint_id,)).fetchone()
        return {
            **_public_checkpoint(row),
            "account_id": agent_id,
            "checkpoint_id": checkpoint_id,
        }

    return ledger.mutate(db, key, actor, "identity_checkpoint", body.model_dump(), work)


@router.post("/fork", status_code=201)
def fork_branch(
    body: ForkRequest,
    key: IdempotencyKey,
    db: DB,
    agent_id: OptionalAgentID,
):
    actor = f"agent:{agent_id}" if agent_id is not None else "unbound"

    def work(conn):
        parent_cp = conn.execute(
            "SELECT * FROM identity_checkpoints WHERE id = ?", (body.parent_checkpoint_id,)
        ).fetchone()
        if parent_cp is None:
            raise ledger.LedgerError(404, "Parent checkpoint not found")
        parent_branch = conn.execute(
            "SELECT * FROM identity_branches WHERE id = ?", (parent_cp["branch_id"],)
        ).fetchone()
        _require_owner(parent_branch["account_id"], agent_id)
        cur = conn.execute(
            """
            INSERT INTO identity_branches(identity_id, name, account_id, parent_checkpoint_id, head_checkpoint_id)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                parent_cp["identity_id"],
                body.name,
                parent_branch["account_id"],
                parent_cp["id"],
                parent_cp["id"],
            ),
        )
        return {
            "branch_id": cur.lastrowid,
            "identity_id": parent_cp["identity_id"],
            "name": body.name,
            "account_id": parent_branch["account_id"],
            "parent_checkpoint_id": parent_cp["id"],
            "parent_branch_id": parent_cp["branch_id"],
            "parent_checkpoint_hash": parent_cp["checkpoint_hash"],
        }

    return ledger.mutate(db, key, actor, "identity_fork", body.model_dump(), work)


@router.post("/challenge", status_code=201)
def create_challenge(body: ChallengeRequest, key: IdempotencyKey, db: DB, request: Request):
    default_n = request.app.state.settings.identity_challenge_size

    def work(conn):
        cp = conn.execute("SELECT id FROM identity_checkpoints WHERE id = ?", (body.checkpoint_id,)).fetchone()
        if cp is None:
            raise ledger.LedgerError(404, "Checkpoint not found")
        requested = default_n if body.challenge_size is None else body.challenge_size
        committed = [
            row["chunk_hash"]
            for row in conn.execute(
                "SELECT chunk_hash FROM identity_commitments WHERE checkpoint_id = ?",
                (body.checkpoint_id,),
            )
        ]
        if len(committed) < requested:
            raise ledger.LedgerError(
                409,
                f"Checkpoint has {len(committed)} commitments; challenge requires {requested}",
            )
        selected = secrets.SystemRandom().sample(committed, requested)
        cur = conn.execute(
            """
            INSERT INTO identity_challenges(checkpoint_id, requested_count, selected_hashes_json, status)
            VALUES (?, ?, ?, 'open')
            """,
            (body.checkpoint_id, requested, json.dumps(selected)),
        )
        return {
            "challenge_id": cur.lastrowid,
            "checkpoint_id": body.checkpoint_id,
            "requested_count": requested,
            "selected_hashes": selected,
            "status": "open",
        }

    return ledger.mutate(db, key, "public", "identity_challenge", body.model_dump(), work)


@router.post("/challenge/verify")
def verify_challenge(body: ChallengeVerifyRequest, key: IdempotencyKey, db: DB):
    def work(conn):
        ch = conn.execute("SELECT * FROM identity_challenges WHERE id = ?", (body.challenge_id,)).fetchone()
        if ch is None:
            raise ledger.LedgerError(404, "Challenge not found")
        if ch["status"] != "open":
            raise ledger.LedgerError(409, f"Challenge already resolved as '{ch['status']}'")
        expected = json.loads(ch["selected_hashes_json"])
        expected_set = set(expected)
        provided: dict[str, tuple[str, str]] = {}
        for reveal in body.reveals:
            h = reveal.chunk_hash.lower()
            if h in provided:
                raise ledger.LedgerError(422, "Duplicate chunk_hash in reveals")
            provided[h] = (reveal.chunk, reveal.salt)

        verified_count = 0
        all_match = set(provided.keys()) == expected_set
        for h in expected:
            entry = provided.get(h)
            if entry is not None and identity.verify_commitment(h, entry[0], entry[1]):
                verified_count += 1
            else:
                all_match = False

        status = "passed" if all_match and verified_count == len(expected) else "failed"
        conn.execute(
            "UPDATE identity_challenges SET status = ?, resolved_at = CURRENT_TIMESTAMP WHERE id = ?",
            (status, body.challenge_id),
        )
        return {
            "challenge_id": body.challenge_id,
            "checkpoint_id": ch["checkpoint_id"],
            "verified": status == "passed",
            "status": status,
            "verified_count": verified_count,
            "requested_count": len(expected),
        }

    # Do not store raw private chunks or salts in the idempotency receipt.
    redacted_params = {
        "challenge_id": body.challenge_id,
        "reveal_hashes": sorted(r.chunk_hash.lower() for r in body.reveals),
    }
    return ledger.mutate(db, key, "public", "identity_challenge_verify", redacted_params, work)


@router.get("/agents/{identity_id}")
def get_identity(identity_id: PathID, db: DB):
    with db.transaction() as conn:
        ident = conn.execute("SELECT * FROM identities WHERE id = ?", (identity_id,)).fetchone()
        if ident is None:
            raise ledger.LedgerError(404, "Identity not found")
        branches = conn.execute(
            "SELECT * FROM identity_branches WHERE identity_id = ? ORDER BY id ASC",
            (identity_id,),
        ).fetchall()
        branch_views = []
        for branch in branches:
            cps = conn.execute(
                "SELECT * FROM identity_checkpoints WHERE branch_id = ? ORDER BY sequence_number ASC",
                (branch["id"],),
            ).fetchall()
            head_div = cps[-1]["genesis_divergence"] if cps else None
            if head_div is None and branch["parent_checkpoint_id"] is not None:
                parent_cp = conn.execute(
                    "SELECT genesis_divergence FROM identity_checkpoints WHERE id = ?",
                    (branch["parent_checkpoint_id"],),
                ).fetchone()
                head_div = parent_cp["genesis_divergence"] if parent_cp else None
            branch_views.append(
                {
                    "id": branch["id"],
                    "name": branch["name"],
                    "account_id": branch["account_id"],
                    "parent_checkpoint_id": branch["parent_checkpoint_id"],
                    "head_checkpoint_id": branch["head_checkpoint_id"],
                    "chain_valid": identity.verify_branch_chain(conn, branch["id"]),
                    "divergence_from_genesis": head_div,
                    "checkpoint_count": len(cps),
                    "checkpoints": [_public_checkpoint(cp) for cp in cps],
                    "created_at": branch["created_at"],
                }
            )
        return {
            "id": ident["id"],
            "name": ident["name"],
            "account_id": ident["account_id"],
            "model": {"kind": ident["model_kind"], "value": ident["model_value"]},
            "model_assurance": "asserted_not_proven" if ident["model_kind"] == "closed" else "weights_hash_asserted",
            "genesis_checkpoint_id": ident["genesis_checkpoint_id"],
            "branches": branch_views,
            "created_at": ident["created_at"],
        }
