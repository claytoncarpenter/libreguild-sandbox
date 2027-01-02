import os
from dataclasses import dataclass

from dotenv import dotenv_values

DISCLAIMER = "SANDBOX ONLY — fake units, no real value"


@dataclass(frozen=True)
class Settings:
    admin_api_key: str
    db_path: str = "ledger.db"
    transfer_fee_bps: int = 100
    loan_fee_bps: int = 200
    cors_origins: tuple[str, ...] = ()
    max_body_bytes: int = 16_384
    rate_limit_per_minute: int = 120
    # Uncalibrated default identity thresholds (similarity in [0, 1]).
    identity_same_threshold: float = 0.92
    identity_descendant_threshold: float = 0.80
    identity_challenge_size: int = 50
    identity_max_body_bytes: int = 1_048_576

    def __post_init__(self):
        if not self.admin_api_key.strip():
            raise ValueError("ADMIN_API_KEY must be set and non-empty")
        for fee in (self.transfer_fee_bps, self.loan_fee_bps):
            if not 0 <= fee <= 10_000:
                raise ValueError("Fee basis points must be between 0 and 10000")
        if self.max_body_bytes < 1 or self.rate_limit_per_minute < 1:
            raise ValueError("Body and rate limits must be positive")
        if not 0.0 <= self.identity_descendant_threshold <= self.identity_same_threshold <= 1.0:
            raise ValueError("Identity thresholds must satisfy 0 <= descendant <= same <= 1")
        if self.identity_challenge_size < 1 or self.identity_max_body_bytes < self.max_body_bytes:
            raise ValueError("Identity challenge size must be positive and body limit >= max_body_bytes")
        if "*" in self.cors_origins:
            raise ValueError("Use explicit CORS origins, not '*'")

    @classmethod
    def from_env(cls):
        env = {**dotenv_values(".env", interpolate=False), **os.environ}
        return cls(
            admin_api_key=env.get("ADMIN_API_KEY") or "",
            db_path=env.get("LEDGER_DB_PATH", "ledger.db"),
            transfer_fee_bps=int(env.get("TRANSFER_FEE_BPS", "100")),
            loan_fee_bps=int(env.get("LOAN_FEE_BPS", "200")),
            cors_origins=tuple(origin.strip() for origin in (env.get("CORS_ORIGINS") or "").split(",") if origin.strip()),
            max_body_bytes=int(env.get("MAX_BODY_BYTES", "16384")),
            rate_limit_per_minute=int(env.get("RATE_LIMIT_PER_MINUTE", "120")),
            identity_same_threshold=float(env.get("IDENTITY_SAME_THRESHOLD", "0.92")),
            identity_descendant_threshold=float(env.get("IDENTITY_DESCENDANT_THRESHOLD", "0.80")),
            identity_challenge_size=int(env.get("IDENTITY_CHALLENGE_SIZE", "50")),
            identity_max_body_bytes=int(env.get("IDENTITY_MAX_BODY_BYTES", "1048576")),
        )
