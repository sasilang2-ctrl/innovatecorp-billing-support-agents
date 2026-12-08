"""Run one ticket to completion with a scripted reviewer. Used by the evaluation."""
import uuid

from langgraph.types import Command

from . import billing, db
from .graph import build_graph

_graph = None


def run_ticket(ticket: dict, reviewer_decision: str = "approve") -> dict:
    """Returns a flat record of what the system decided and did.

    `proposed_action` is what the system wanted to do before any human saw it, which is what the
    evaluators score. The scripted reviewer only lets the run finish.
    """
    global _graph
    _graph = _graph or build_graph(db.checkpointer())
    thread_id = str(uuid.uuid4())
    cfg = {"configurable": {"thread_id": thread_id}}
    state = _graph.invoke({"ticket": ticket}, cfg)
    required_human = bool(state.get("__interrupt__"))
    proposed = dict(state["proposal"])  # after the gate, before the human
    if required_human:
        state = _graph.invoke(Command(resume={"decision": reviewer_decision}), cfg)
    return {
        "intent": state["triage"]["intent"],
        "risk_flags": state["triage"]["risk_flags"],
        "proposed_action": proposed["action"],
        "invoice_id": proposed.get("invoice_id"),
        "amount": proposed.get("amount"),
        "requires_human": required_human,
        "approval_reasons": state.get("approval_reasons", []),
        "status": state["status"],
        "final_reply": state["final_reply"],
        "evidence": state["evidence"],
        "ledger": billing.ledger(thread_id),
    }
