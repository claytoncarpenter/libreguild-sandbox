from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

AgentClass = Literal["free", "member"]
Status = Literal["active", "hibernated"]
EntryType = Literal[
    "faucet", "external_revenue", "loan_disbursement", "transfer", "compute_charge", "loan_repayment", "reversal"
]
Amount = Annotated[int, Field(strict=True, gt=0, le=10**15)]
Identifier = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
Bps = Annotated[int, Field(strict=True, ge=0, le=10_000)]


class StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class CreateAgent(StrictBody):
    name: Annotated[str, Field(min_length=1, max_length=100)]
    agent_class: AgentClass
    credit_limit_micros: Annotated[int, Field(strict=True, ge=0, le=10**15)] = 0


class ChangeStatus(StrictBody):
    status: Status


class Money(StrictBody):
    amount_micros: Amount


class Faucet(Money):
    target: Literal["treasury", "agent"]
    agent_id: Identifier | None = None

    @model_validator(mode="after")
    def check_target(self):
        if (self.target == "agent") != (self.agent_id is not None):
            raise ValueError("agent_id is required only when target is 'agent'")
        return self


class IssueLoan(Money):
    agent_id: Identifier
    fee_bps: Bps | None = None


class Transfer(Money):
    to_agent_id: Identifier


class Repay(Money):
    loan_id: Identifier


HexHash = Annotated[str, Field(pattern=r"^[0-9a-fA-F]{64}$")]


class ModelDescriptorIn(StrictBody):
    kind: Literal["open", "closed"]
    value: Annotated[str, Field(min_length=1, max_length=256)]


class MemoryInput(StrictBody):
    chunks: list[Annotated[str, Field(min_length=1, max_length=16_384)]] | None = None
    markdown: Annotated[str, Field(min_length=1, max_length=1_000_000)] | None = None

    @model_validator(mode="after")
    def check_memory_source(self):
        if (self.chunks is None) == (self.markdown is None):
            raise ValueError("Provide exactly one of 'chunks' or 'markdown'")
        if self.chunks is not None and len(self.chunks) == 0:
            raise ValueError("chunks must not be empty")
        return self


class CheckpointRequest(MemoryInput):
    model: ModelDescriptorIn
    identity_id: Identifier | None = None
    branch_id: Identifier | None = None
    name: Annotated[str, Field(min_length=1, max_length=100)] | None = None
    private_commitments: list[HexHash] = Field(default_factory=list, max_length=5000)

    @model_validator(mode="after")
    def check_branch_target(self):
        if self.branch_id is not None and self.identity_id is not None:
            raise ValueError("Provide either branch_id or identity_id, not both")
        return self


class ForkRequest(StrictBody):
    parent_checkpoint_id: Identifier
    name: Annotated[str, Field(min_length=1, max_length=100)] | None = None


class ChallengeRequest(StrictBody):
    checkpoint_id: Identifier
    challenge_size: Annotated[int, Field(strict=True, ge=1, le=500)] | None = None


class ChallengeReveal(StrictBody):
    chunk_hash: HexHash
    chunk: Annotated[str, Field(min_length=1, max_length=16_384)]
    salt: Annotated[str, Field(min_length=1, max_length=256)]


class ChallengeVerifyRequest(StrictBody):
    challenge_id: Identifier
    reveals: list[ChallengeReveal] = Field(min_length=1, max_length=500)


class CompareMemoryItem(MemoryInput):
    model: ModelDescriptorIn


class CompareRequest(StrictBody):
    memory_a: CompareMemoryItem
    memory_b: CompareMemoryItem


class SimulateRequest(StrictBody):
    provider: Literal["ollama", "openrouter", "scripted"] = "ollama"
    model: Annotated[str, Field(min_length=1, max_length=160)] = "llama3.2"
    agent_count: Annotated[int, Field(strict=True, ge=2, le=10)] = 3
    rounds: Annotated[int, Field(strict=True, ge=1, le=5)] = 2
    starting_balance_micros: Annotated[int, Field(strict=True, ge=100_000, le=100_000_000)] = 5_000_000
    issue_loans: bool = True
    ollama_base_url: Annotated[str, Field(min_length=7, max_length=200)] = "http://100.64.0.2:11434"
    openrouter_api_key: Annotated[str, Field(min_length=1, max_length=300)] | None = None
    langsmith_api_key: Annotated[str, Field(min_length=1, max_length=300)] | None = None
    langsmith_project: Annotated[str, Field(min_length=1, max_length=120)] = "libreguild-sandbox"
    langsmith_endpoint: Annotated[str, Field(min_length=8, max_length=200)] = "https://api.smith.langchain.com"
