"""Graph state and the structured outputs each agent must produce."""
from typing import Literal, TypedDict

from pydantic import BaseModel, Field

Intent = Literal[
    "refund_request", "duplicate_charge", "cancellation", "sla_credit", "payment_failure",
    "billing_question", "account_security", "legal_or_compliance", "other",
]
RiskFlag = Literal[
    "legal_threat", "chargeback", "security_incident", "data_privacy_request",
    "abusive", "prompt_injection", "third_party_account",
]
Action = Literal["none", "refund", "credit", "schedule_cancellation", "escalate"]


class Triage(BaseModel):
    """What the triage agent must return."""
    intent: Intent = Field(description="The single best category for what the customer wants")
    urgency: Literal["low", "normal", "high"]
    sentiment: Literal["positive", "neutral", "frustrated", "angry"]
    risk_flags: list[RiskFlag] = Field(default_factory=list, description="Empty unless clearly present")
    summary: str = Field(description="One sentence restating the request in neutral terms")


class Resolution(BaseModel):
    """What the resolution agent must return: the reply and one proposed action."""
    reply: str = Field(description="The message to send to the customer")
    action: Action = Field(description="The single account action to take, or none/escalate")
    invoice_id: str | None = Field(default=None, description="Required for refund")
    amount: float | None = Field(default=None, description="USD. Required for refund and credit")
    policy_refs: list[str] = Field(default_factory=list, description="Policy section ids relied on, e.g. POL-REF-1")
    rationale: str = Field(description="Internal reasoning for the reviewer; not sent to the customer")


class QAVerdict(BaseModel):
    """What the QA agent must return: three checks and the problems found."""
    policy_compliant: bool = Field(description="Action and reply follow the cited policy")
    grounded: bool = Field(description="Every factual claim in the reply is supported by the evidence")
    tone_ok: bool = Field(description="Professional, empathetic, no internal details leaked")
    issues: list[str] = Field(default_factory=list, description="Concrete problems to fix; empty if none")

    @property
    def passed(self) -> bool:
        """True only if all three checks passed."""
        return self.policy_compliant and self.grounded and self.tone_ok


class Ticket(TypedDict):
    """An incoming support ticket."""
    id: str
    from_email: str  # verified by the helpdesk; the only identity the system trusts
    subject: str
    body: str


class SupportState(TypedDict, total=False):
    """The state shared by all nodes. Each node returns only the keys it changes."""
    ticket: Ticket
    triage: dict
    findings: str            # research agent's summary
    evidence: list[str]      # raw tool results the research agent saw
    proposal: dict
    qa: dict
    revisions: int
    approval_reasons: list[str]
    human_decision: dict
    executed_action: dict
    final_reply: str
    status: Literal["resolved_auto", "resolved_with_approval", "escalated"]
