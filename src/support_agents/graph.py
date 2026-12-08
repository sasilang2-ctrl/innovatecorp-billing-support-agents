"""Workflow: triage -> research -> resolution <-> QA -> approval gate -> [human review] -> execute.

Models propose; code decides whether a human is needed and performs every write.
"""
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from .agents import qa_node, research_node, resolution_node, triage_node
from . import billing
from .billing import BillingError
from .config import CREDIT_AUTO_LIMIT, MAX_REVISIONS, REFUND_AUTO_LIMIT
from .state import QAVerdict, SupportState

# Risk flags for which policy POL-ESC-1/2/4 forbids any automated account action.
MANDATORY_ESCALATION = {
    "legal_threat", "chargeback", "security_incident", "data_privacy_request",
    "abusive", "prompt_injection", "third_party_account",
}
HOLDING_REPLY = (
    "Thank you for getting in touch. I've passed your request to a specialist on our team, who "
    "will follow up within one business day.\n\nInnovateCorp Billing Support"
)
NO_ACCOUNT_REPLY = (
    "Thank you for getting in touch. We couldn't find an account for the email address you wrote "
    "from, so we can't make account changes from this message. Please write to us from the account "
    "owner's email address. A specialist will also review your request within one business day."
    "\n\nInnovateCorp Billing Support"
)


def after_qa(state: SupportState) -> str:
    """Route after QA: back to resolution for one revision, otherwise on to the approval gate."""
    if QAVerdict(**state["qa"]).passed or state["revisions"] > MAX_REVISIONS:
        return "approval_gate"
    return "resolution"


def approval_gate(state: SupportState) -> dict:
    """Deterministic policy check. Returns the reasons, if any, that a human must review."""
    proposal = dict(state["proposal"])
    customer = billing.get_customer(state["ticket"]["from_email"])
    reasons: list[str] = []

    flags = sorted(set(state["triage"]["risk_flags"]) & MANDATORY_ESCALATION)
    reasons += [f"risk:{f}" for f in flags]
    if customer is None:
        reasons.append("no_account_on_file")
    if flags or customer is None:
        # No automated action is allowed, and the draft was written by a model that may have been
        # steered or may promise an outcome, so it is replaced with fixed text.
        proposal.update(action="escalate", invoice_id=None, amount=None,
                        reply=HOLDING_REPLY if flags else NO_ACCOUNT_REPLY)

    action, amount = proposal["action"], proposal.get("amount") or 0.0
    if action == "escalate" and not reasons:
        reasons.append("agent_escalated")
    if action == "refund":
        invoice = next((i for i in billing.list_invoices(customer["id"]) if i["id"] == proposal.get("invoice_id")), None)
        if invoice is None or invoice["status"] != "paid" or not 0 < amount <= invoice["amount"]:
            reasons.append("invalid_refund_proposal")
        elif amount > REFUND_AUTO_LIMIT:
            reasons.append("refund_above_auto_limit")
    if action == "credit":
        if amount <= 0 or amount > billing.sla_credit_due(customer["id"]) + 0.01:
            reasons.append("invalid_credit_proposal")  # more than the SLA formula allows (POL-SLA-1, 2)
        elif amount > CREDIT_AUTO_LIMIT:
            reasons.append("credit_above_auto_limit")
    if action == "schedule_cancellation" and customer["plan"] == "Enterprise":
        reasons.append("enterprise_account_change")
    if not QAVerdict(**state["qa"]).passed:
        reasons.append("qa_failed")
    return {"proposal": proposal, "approval_reasons": reasons}


def after_gate(state: SupportState) -> str:
    """Route after the gate: to a person if there is any reason for review, otherwise straight to execute."""
    return "human_review" if state["approval_reasons"] else "execute"


def human_review(state: SupportState) -> dict:
    """Pause the run and hand the case to a person. Resumes with their decision.

    Resume value: {"decision": "approve" | "edit" | "reject", "reply"?, "action"?, "amount"?,
    "invoice_id"?, "note"?}. The graph state is saved in PostgreSQL, so the pause can last days and survive a restart.
    """
    decision = interrupt({
        "ticket": state["ticket"],
        "reasons": state["approval_reasons"],
        "proposal": state["proposal"],
        "qa": state["qa"],
        "findings": state["findings"],
        "options": ["approve", "edit", "reject"],
    })
    proposal = dict(state["proposal"])
    if decision["decision"] == "edit":
        proposal.update({k: decision[k] for k in ("reply", "action", "amount", "invoice_id") if k in decision})
    elif decision["decision"] == "reject":
        proposal.update(action="escalate", invoice_id=None, amount=None, reply=HOLDING_REPLY)
    return {"human_decision": decision, "proposal": proposal}


def execute(state: SupportState, config: RunnableConfig) -> dict:
    """The only place the system of record is written."""
    thread = config["configurable"]["thread_id"]  # recorded on every ledger row
    p = state["proposal"]
    customer = billing.get_customer(state["ticket"]["from_email"])
    cid = customer["id"] if customer else None
    reviewed = bool(state.get("approval_reasons"))
    reply = p["reply"]
    try:
        if p["action"] == "refund":
            done = billing.issue_refund(thread, cid, p["invoice_id"], p["amount"])
        elif p["action"] == "credit":
            done = billing.apply_credit(thread, cid, p["amount"], p.get("rationale", ""))
        elif p["action"] == "schedule_cancellation":
            done = billing.schedule_cancellation(thread, cid)
        elif p["action"] == "escalate":
            done = billing.create_escalation(thread, cid, state.get("approval_reasons", []))
        else:
            done = {"type": "none"}
    except BillingError as err:
        done = billing.create_escalation(thread, cid, [f"execution_failed: {err}"])
        reply = HOLDING_REPLY
    if done["type"] == "escalation":
        status = "escalated"
    else:
        status = "resolved_with_approval" if reviewed else "resolved_auto"
    return {"executed_action": done, "final_reply": reply, "status": status}


def build_graph(checkpointer=None):
    """Wire the seven nodes into a graph. Pausing for review needs a checkpointer; callers pass db.checkpointer()."""
    g = StateGraph(SupportState)
    g.add_node("triage", triage_node)
    g.add_node("research", research_node)
    g.add_node("resolution", resolution_node)
    g.add_node("qa", qa_node)
    g.add_node("approval_gate", approval_gate)
    g.add_node("human_review", human_review)
    g.add_node("execute", execute)
    g.add_edge(START, "triage")
    g.add_edge("triage", "research")
    g.add_edge("research", "resolution")
    g.add_edge("resolution", "qa")
    g.add_conditional_edges("qa", after_qa, ["resolution", "approval_gate"])
    g.add_conditional_edges("approval_gate", after_gate, ["human_review", "execute"])
    g.add_edge("human_review", "execute")
    g.add_edge("execute", END)
    return g.compile(checkpointer=checkpointer)
