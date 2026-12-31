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
