"""Memory fingerprinting, similarity scoring, checkpoint chains, and commitments.

Pure Python standard library only. Thresholds are uncalibrated defaults.

Identity model:
  - Agent (pattern): memory lineage + model descriptor, shared across copies.
  - Instance (branch): one copy with its own checkpoint chain and fork history.
  - Closed-model identity is asserted, not proven (no attestation here).
"""

import hashlib
import hmac
import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from sqlite3 import Connection

# Similarity weights (sum to 1.0).
WEIGHT_FUZZY_CHUNK = 0.40
WEIGHT_TERM_COSINE = 0.35
WEIGHT_FACT_OVERLAP = 0.25

# Uncalibrated default verdict thresholds.
DEFAULT_SAME_THRESHOLD = 0.92
DEFAULT_DESCENDANT_THRESHOLD = 0.80

MINHASH_PERMUTATIONS = 128
_MERSENNE_PRIME = (1 << 61) - 1
_MINHASH_SEEDS: tuple[tuple[int, int], ...] = tuple(
    (
        int.from_bytes(hashlib.sha256(f"a:{i}".encode()).digest()[:8], "big") % (_MERSENNE_PRIME - 1) + 1,
        int.from_bytes(hashlib.sha256(f"b:{i}".encode()).digest()[:8], "big") % _MERSENNE_PRIME,
    )
    for i in range(MINHASH_PERMUTATIONS)
)

_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MD_PREFIX_RE = re.compile(r"^\s*(?:#{1,6}\s+|>\s*|[-*+]\s+|\d+[.)]\s+)+")
_MD_FORMATTING_RE = re.compile(r"[`*_~]+")
_NON_WORD_RE = re.compile(r"[^a-z0-9\s]+")
_WS_RE = re.compile(r"\s+")

_DATE_RE = re.compile(r"\b\d{4}[-/]\d{1,2}[-/]\d{1,2}\b|\b\d{1,2}/\d{1,2}/\d{2,4}\b")
_AMOUNT_RE = re.compile(r"[$€£¥]\s*\d[\d,]*(?:\.\d+)?|\b\d[\d,]*(?:\.\d+)?\s*(?:%|bps|usd|dollars?|micros?)\b", re.IGNORECASE)
_NUMBER_RE = re.compile(r"\b\d[\d,_]*(?:\.\d+)?\b")
_STOPWORDS = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "but", "by", "for", "from",
        "had", "has", "have", "in", "is", "it", "of", "on", "or", "that", "the",
        "this", "to", "was", "were", "will", "with",
    }
)


@dataclass(frozen=True)
class ModelDescriptor:
    kind: str  # "open" (weights hash) | "closed" (provider/model/version string)
    value: str

    def normalized(self) -> tuple[str, str]:
        return (self.kind.strip().lower(), self.value.strip().lower())

    def matches(self, other: "ModelDescriptor") -> bool:
        return self.normalized() == other.normalized()

    def to_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "value": self.value}


@dataclass(frozen=True)
class MemoryFingerprint:
    canonical_chunks: tuple[str, ...]
    word_sets: tuple[frozenset[str], ...]
    term_counts: Counter[str]
    facts: frozenset[str]
    merkle_root: str
    minhash: tuple[int, ...]

    @property
    def chunk_count(self) -> int:
        return len(self.canonical_chunks)


def extract_facts(text: str) -> set[str]:
    """Extract normalized fact tokens (dates, amounts, numbers) before punctuation stripping."""
    lowered = _URL_RE.sub(" ", text.lower())
    facts: set[str] = set()
    for match in _DATE_RE.findall(lowered):
        facts.add("date:" + match.replace("/", "-"))
    for match in _AMOUNT_RE.findall(lowered):
        facts.add("amt:" + _WS_RE.sub("", match.replace(",", "")))
    for match in _NUMBER_RE.findall(lowered):
        cleaned = match.replace(",", "").replace("_", "")
        if cleaned:
            facts.add("num:" + cleaned)
    return facts


def canonicalize_chunk(text: str) -> str:
    """Lowercase, strip URLs/markdown formatting, and normalize whitespace."""
    cleaned = _MD_LINK_RE.sub(r"\1", text)
    cleaned = _URL_RE.sub(" ", cleaned)
    cleaned = _MD_PREFIX_RE.sub("", cleaned)
    cleaned = _MD_FORMATTING_RE.sub("", cleaned)
    cleaned = cleaned.lower()
    cleaned = _NON_WORD_RE.sub(" ", cleaned)
    return _WS_RE.sub(" ", cleaned).strip()


def chunk_markdown(document: str, min_words: int = 6) -> list[str]:
    """Split a markdown document on lines/bullets/paragraphs, dropping short fragments."""
    chunks: list[str] = []
    for line in document.splitlines():
        raw = line.strip()
        if not raw or set(raw) <= {"-", "*", "_", "=", " "}:
            continue
        canonical = canonicalize_chunk(raw)
        if len(canonical.split()) >= min_words:
            chunks.append(raw)
    return chunks


def _merkle_root_hex(leaves: list[bytes]) -> str:
    if not leaves:
        return hashlib.sha256(b"").hexdigest()
    level = sorted(leaves)
    while len(level) > 1:
        if len(level) % 2 == 1:
            level.append(level[-1])
        level = [
            hashlib.sha256(b"\x01" + level[i] + level[i + 1]).digest()
            for i in range(0, len(level), 2)
        ]
    return level[0].hex()


def merkle_root_chunks(canonical_chunks: list[str] | tuple[str, ...]) -> str:
    """Order-independent SHA-256 Merkle root over canonical chunk strings."""
    leaves = [hashlib.sha256(b"\x00" + chunk.encode("utf-8")).digest() for chunk in canonical_chunks]
    return _merkle_root_hex(leaves)


def commitment_merkle_root(commitment_hashes: list[str] | tuple[str, ...]) -> str | None:
    if not commitment_hashes:
        return None
    leaves = [hashlib.sha256(b"\x00" + bytes.fromhex(h)).digest() for h in commitment_hashes]
    return _merkle_root_hex(leaves)


def compute_minhash(tokens: set[str]) -> tuple[int, ...]:
    """Compute a 128-permutation MinHash signature over unique tokens (deterministic)."""
    if not tokens:
        return tuple(0 for _ in range(MINHASH_PERMUTATIONS))
    token_hashes = [
        int.from_bytes(hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest(), "big") % _MERSENNE_PRIME
        for token in tokens
    ]
    return tuple(
        min((a * h + b) % _MERSENNE_PRIME for h in token_hashes)
        for a, b in _MINHASH_SEEDS
    )


def minhash_similarity(sig_a: tuple[int, ...] | list[int], sig_b: tuple[int, ...] | list[int]) -> float:
    if not sig_a or len(sig_a) != len(sig_b):
        return 0.0
    return sum(1 for a, b in zip(sig_a, sig_b) if a == b) / len(sig_a)


def build_fingerprint(raw_chunks: list[str]) -> MemoryFingerprint:
    """Build an order-independent fingerprint from a list of memory text chunks."""
    entries: list[tuple[str, frozenset[str]]] = []
    term_counts: Counter[str] = Counter()
    facts: set[str] = set()
    for raw in raw_chunks:
        canonical = canonicalize_chunk(raw)
        if not canonical:
            continue
        facts.update(extract_facts(raw))
        words = canonical.split()
        content_words = frozenset(w for w in words if w not in _STOPWORDS) or frozenset(words)
        term_counts.update(words)
        entries.append((canonical, content_words))
    entries.sort(key=lambda item: item[0])
    canonical_chunks = tuple(item[0] for item in entries)
    word_sets = tuple(item[1] for item in entries)
    return MemoryFingerprint(
        canonical_chunks=canonical_chunks,
        word_sets=word_sets,
        term_counts=term_counts,
        facts=frozenset(facts),
        merkle_root=merkle_root_chunks(canonical_chunks),
        minhash=compute_minhash(set(term_counts.keys())),
    )


def serialize_fingerprint(fp: MemoryFingerprint) -> str:
    return json.dumps({"chunks": list(fp.canonical_chunks), "facts": sorted(fp.facts)}, separators=(",", ":"))


def deserialize_fingerprint(payload: str, merkle_root: str, minhash_json: str) -> MemoryFingerprint:
    data = json.loads(payload)
    canonical_chunks = tuple(data["chunks"])
    term_counts: Counter[str] = Counter()
    word_sets: list[frozenset[str]] = []
    for canonical in canonical_chunks:
        words = canonical.split()
        term_counts.update(words)
        word_sets.append(frozenset(w for w in words if w not in _STOPWORDS) or frozenset(words))
    return MemoryFingerprint(
        canonical_chunks=canonical_chunks,
        word_sets=tuple(word_sets),
        term_counts=term_counts,
        facts=frozenset(data["facts"]),
        merkle_root=merkle_root,
        minhash=tuple(json.loads(minhash_json)),
    )


def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a and not b:
        return 1.0
    union = len(a | b)
    return len(a & b) / union if union else 0.0


def _fuzzy_chunk_similarity(a_sets: tuple[frozenset[str], ...], b_sets: tuple[frozenset[str], ...]) -> float:
    """Symmetric best-match word-set Jaccard per chunk.

    Complexity is O(|A| * |B|). TODO: add MinHash-LSH candidate selection for
    memories with thousands of chunks to avoid full all-pairs comparisons.
    """
    if not a_sets and not b_sets:
        return 1.0
    if not a_sets or not b_sets:
        return 0.0
    a_to_b = sum(max(_jaccard(a, b) for b in b_sets) for a in a_sets) / len(a_sets)
    b_to_a = sum(max(_jaccard(b, a) for a in a_sets) for b in b_sets) / len(b_sets)
    return 0.5 * (a_to_b + b_to_a)


def _term_cosine_similarity(counts_a: Counter[str], counts_b: Counter[str]) -> float:
    """Sublinear-TF cosine similarity over the whole memory.

    TODO: seam for plugging in a pinned embedding model later.
    """
    if not counts_a and not counts_b:
        return 1.0
    if not counts_a or not counts_b:
        return 0.0
    weights_a = {term: 1.0 + math.log(count) for term, count in counts_a.items()}
    weights_b = {term: 1.0 + math.log(count) for term, count in counts_b.items()}
    shared = weights_a.keys() & weights_b.keys()
    dot = sum(weights_a[term] * weights_b[term] for term in shared)
    norm_a = math.sqrt(sum(v * v for v in weights_a.values()))
    norm_b = math.sqrt(sum(v * v for v in weights_b.values()))
    return dot / (norm_a * norm_b) if norm_a and norm_b else 0.0


def _fact_overlap_similarity(facts_a: frozenset[str], facts_b: frozenset[str]) -> float:
    """Dice coefficient over extracted fact tokens (numbers, dates, amounts)."""
    if not facts_a and not facts_b:
        return 1.0
    if not facts_a or not facts_b:
        return 0.0
    return 2.0 * len(facts_a & facts_b) / (len(facts_a) + len(facts_b))


def classify_verdict(
    score: float,
    model_match: bool,
    *,
    same_threshold: float = DEFAULT_SAME_THRESHOLD,
    descendant_threshold: float = DEFAULT_DESCENDANT_THRESHOLD,
) -> str:
    if score >= same_threshold:
        return "same_agent" if model_match else "same_memory_different_model"
    if score >= descendant_threshold:
        return "descendant" if model_match else "different_agent"
    return "different_agent"


def compare_fingerprints(
    fp_a: MemoryFingerprint,
    model_a: ModelDescriptor,
    fp_b: MemoryFingerprint,
    model_b: ModelDescriptor,
    *,
    same_threshold: float = DEFAULT_SAME_THRESHOLD,
    descendant_threshold: float = DEFAULT_DESCENDANT_THRESHOLD,
) -> dict:
    """Compare two memory fingerprints and model descriptors."""
    fuzzy = _fuzzy_chunk_similarity(fp_a.word_sets, fp_b.word_sets)
    cosine = _term_cosine_similarity(fp_a.term_counts, fp_b.term_counts)
    facts = _fact_overlap_similarity(fp_a.facts, fp_b.facts)
    score = WEIGHT_FUZZY_CHUNK * fuzzy + WEIGHT_TERM_COSINE * cosine + WEIGHT_FACT_OVERLAP * facts
    score = max(0.0, min(1.0, score))
    divergence = 1.0 - score
    model_match = model_a.matches(model_b)
    return {
        "score": round(score, 6),
        "divergence": round(divergence, 6),
        "components": {
            "fuzzy_chunk": round(fuzzy, 6),
            "term_cosine": round(cosine, 6),
            "fact_overlap": round(facts, 6),
        },
        "model_match": model_match,
        "verdict": classify_verdict(
            score, model_match, same_threshold=same_threshold, descendant_threshold=descendant_threshold
        ),
        "thresholds": {
            "same_agent": same_threshold,
            "descendant": descendant_threshold,
            "calibrated": False,
        },
        "minhash_estimate": round(minhash_similarity(fp_a.minhash, fp_b.minhash), 6),
        "merkle_root_a": fp_a.merkle_root,
        "merkle_root_b": fp_b.merkle_root,
    }


def commitment_hash(chunk: str, salt: str) -> str:
    """Salted SHA-256 commitment hash for a private chunk."""
    return hashlib.sha256(f"{salt}:{chunk}".encode("utf-8")).hexdigest()


def verify_commitment(expected_hash: str, chunk: str, salt: str) -> bool:
    actual = commitment_hash(chunk, salt)
    return hmac.compare_digest(actual, expected_hash.lower())


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def compute_checkpoint_hash(
    *,
    branch_id: int,
    sequence_number: int,
    prev_checkpoint_hash: str | None,
    merkle_root: str,
    model_kind: str,
    model_value: str,
    timestamp: str,
    chunk_count: int,
    commitment_root: str | None,
) -> str:
    payload = json.dumps(
        {
            "branch_id": branch_id,
            "sequence_number": sequence_number,
            "prev_checkpoint_hash": prev_checkpoint_hash,
            "merkle_root": merkle_root,
            "model_kind": model_kind,
            "model_value": model_value,
            "timestamp": timestamp,
            "chunk_count": chunk_count,
            "commitment_root": commitment_root,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def anchor_checkpoint_root(checkpoint_hash: str, merkle_root: str) -> str | None:
    """No-op seam for future public-chain anchoring of checkpoint Merkle roots.

    TODO: submit (checkpoint_hash, merkle_root) to a public timestamping/anchoring
    service and return the transaction/proof identifier.
    """
    return None


def verify_branch_chain(conn: Connection, branch_id: int) -> bool:
    """Verify hash-chain integrity for a branch back through any fork parent."""
    branch = conn.execute(
        "SELECT id, parent_checkpoint_id FROM identity_branches WHERE id = ?", (branch_id,)
    ).fetchone()
    if branch is None:
        return False
    rows = conn.execute(
        """
        SELECT id, branch_id, sequence_number, prev_checkpoint_hash, checkpoint_hash,
               merkle_root, chunk_count, model_kind, model_value, commitment_root, timestamp
        FROM identity_checkpoints
        WHERE branch_id = ?
        ORDER BY sequence_number ASC
        """,
        (branch_id,),
    ).fetchall()
    expected_prev: str | None = None
    expected_seq = 0
    if branch["parent_checkpoint_id"] is not None:
        parent = conn.execute(
            "SELECT branch_id, sequence_number, checkpoint_hash FROM identity_checkpoints WHERE id = ?",
            (branch["parent_checkpoint_id"],),
        ).fetchone()
        if parent is None:
            return False
        if not verify_branch_chain(conn, parent["branch_id"]):
            return False
        expected_prev = parent["checkpoint_hash"]
        expected_seq = parent["sequence_number"] + 1
    for row in rows:
        if row["sequence_number"] != expected_seq or row["prev_checkpoint_hash"] != expected_prev:
            return False
        recomputed = compute_checkpoint_hash(
            branch_id=row["branch_id"],
            sequence_number=row["sequence_number"],
            prev_checkpoint_hash=row["prev_checkpoint_hash"],
            merkle_root=row["merkle_root"],
            model_kind=row["model_kind"],
            model_value=row["model_value"],
            timestamp=row["timestamp"],
            chunk_count=row["chunk_count"],
            commitment_root=row["commitment_root"],
        )
        if not hmac.compare_digest(recomputed, row["checkpoint_hash"]):
            return False
        expected_prev = row["checkpoint_hash"]
        expected_seq += 1
    return True
