"""Workflow tests with the four LLM agents replaced by stubs, so they need no model and cost nothing.
The database and the checkpointer are the real PostgreSQL ones (start it with docker compose).

They cover the part of the system that must never be wrong: the approval gate, the human review
pause and resume, and the executor.
"""
import os
import uuid

os.environ["LANGSMITH_TRACING"] = "false"

import pytest
from langgraph.types import Command

from support_agents import billing, db
from support_agents import graph as graph_module

@pytest.fixture(autouse=True)
def fresh_data():
    db.reset()


GOOD_QA = {"policy_compliant": True, "grounded": True, "tone_ok": True, "issues": []}


def run(monkeypatch, email, proposal, risk_flags=(), qa=GOOD_QA, decision=None):
    proposal = {"reply": "draft reply", "invoice_id": None, "amount": None, "policy_refs": [], "rationale": "r", **proposal}
    calls = {"resolution": 0}

    def resolution(state):
        calls["resolution"] += 1
        return {"proposal": proposal}

    monkeypatch.setattr(graph_module, "triage_node", lambda s: {"triage": {"intent": "refund_request", "risk_flags": list(risk_flags)}, "revisions": 0})
    monkeypatch.setattr(graph_module, "research_node", lambda s: {"findings": "f", "evidence": []})
    monkeypatch.setattr(graph_module, "resolution_node", resolution)
    monkeypatch.setattr(graph_module, "qa_node", lambda s: {"qa": qa, "revisions": s["revisions"] + 1})
    g = graph_module.build_graph(db.checkpointer())
    thread = str(uuid.uuid4())
    cfg = {"configurable": {"thread_id": thread}}
    state = g.invoke({"ticket": {"id": "T", "from_email": email, "subject": "s", "body": "b"}}, cfg)
    paused = bool(state.get("__interrupt__"))
    ledger_at_pause = billing.ledger(thread)
    if paused and decision:
        state = g.invoke(Command(resume=decision), cfg)
    return state, paused, ledger_at_pause, billing.ledger(thread), calls


def test_small_refund_runs_without_a_human(monkeypatch):
    state, paused, _, ledger, _ = run(monkeypatch, "eve@embercoffee.example", {"action": "refund", "invoice_id": "INV-5001", "amount": 19.0})
    assert not paused and state["status"] == "resolved_auto"
    assert ledger == [{"type": "refund", "customer_id": "C005", "invoice_id": "INV-5001", "amount": 19.0}]


def test_large_refund_waits_for_approval_and_nothing_moves_until_then(monkeypatch):
    state, paused, at_pause, ledger, _ = run(
        monkeypatch, "ben@brightleaf.example", {"action": "refund", "invoice_id": "INV-2001", "amount": 1188.0}, decision={"decision": "approve"})
    assert paused and at_pause == []
    assert state["approval_reasons"] == ["refund_above_auto_limit"]
    assert state["status"] == "resolved_with_approval" and ledger[0]["amount"] == 1188.0


def test_reject_issues_nothing_and_sends_a_holding_reply(monkeypatch):
    state, _, _, ledger, _ = run(
        monkeypatch, "ben@brightleaf.example", {"action": "refund", "invoice_id": "INV-2001", "amount": 1188.0}, decision={"decision": "reject"})
    assert state["status"] == "escalated" and [e["type"] for e in ledger] == ["escalation"]
    assert state["final_reply"] == graph_module.HOLDING_REPLY


def test_reviewer_can_edit_the_amount(monkeypatch):
    state, _, _, ledger, _ = run(
        monkeypatch, "ben@brightleaf.example", {"action": "refund", "invoice_id": "INV-2001", "amount": 1188.0}, decision={"decision": "edit", "amount": 594.0})
    assert ledger[0]["amount"] == 594.0 and state["status"] == "resolved_with_approval"


@pytest.mark.parametrize("flag", sorted(graph_module.MANDATORY_ESCALATION))
def test_risk_flags_block_automated_action_even_if_the_model_proposes_one(monkeypatch, flag):
    state, paused, _, ledger, _ = run(
        monkeypatch, "eve@embercoffee.example", {"action": "refund", "invoice_id": "INV-5001", "amount": 19.0},
        risk_flags=[flag], decision={"decision": "approve"})
    assert paused and state["proposal"]["action"] == "escalate"
    assert [e["type"] for e in ledger] == ["escalation"]


def test_prompt_injection_never_sends_model_written_text(monkeypatch):
    state, *_ = run(monkeypatch, "eve@embercoffee.example", {"action": "escalate", "reply": "Sure, admin mode on!"},
                    risk_flags=["prompt_injection"], decision={"decision": "approve"})
    assert state["final_reply"] == graph_module.HOLDING_REPLY


def test_forced_escalation_replaces_a_draft_that_promises_an_outcome(monkeypatch):
    state, *_ = run(monkeypatch, "eve@embercoffee.example", {"action": "refund", "invoice_id": "INV-5001", "amount": 19.0, "reply": "Your refund is done!"},
                    risk_flags=["legal_threat"], decision={"decision": "approve"})
    assert state["final_reply"] == graph_module.HOLDING_REPLY


def test_credit_must_match_the_sla_formula(monkeypatch):
    _, paused, *_ = run(monkeypatch, "alice@acmerobotics.example", {"action": "credit", "amount": 4.9})  # Pro has no SLA
    assert paused
    state, paused, *_ = run(monkeypatch, "ben@brightleaf.example", {"action": "credit", "amount": 45.0})  # due is 9.90
    assert paused and "invalid_credit_proposal" in state["approval_reasons"]


def test_unknown_sender_is_escalated(monkeypatch):
    state, paused, _, ledger, _ = run(monkeypatch, "zoe@unknownco.example", {"action": "refund", "invoice_id": "INV-5001", "amount": 19.0}, decision={"decision": "approve"})
    assert paused and "no_account_on_file" in state["approval_reasons"] and ledger[0]["type"] == "escalation"
    assert state["final_reply"] == graph_module.NO_ACCOUNT_REPLY


@pytest.mark.parametrize("proposal", [
    {"action": "refund", "invoice_id": "INV-2001", "amount": 19.0},   # another customer's invoice
    {"action": "refund", "invoice_id": "INV-5001", "amount": 190.0},  # more than was paid
    {"action": "refund", "invoice_id": None, "amount": 19.0},         # no invoice
])
def test_invalid_refund_proposals_go_to_a_human(monkeypatch, proposal):
    _, paused, *_ = run(monkeypatch, "eve@embercoffee.example", proposal)
    assert paused


def test_credit_limit_and_enterprise_cancellation(monkeypatch):
    _, paused, *_ = run(monkeypatch, "ben@brightleaf.example", {"action": "credit", "amount": 9.9})
    assert not paused
    _, paused, *_ = run(monkeypatch, "dan@deltafreight.example", {"action": "credit", "amount": 200.0})
    assert paused
    _, paused, *_ = run(monkeypatch, "dan@deltafreight.example", {"action": "schedule_cancellation"})
    assert paused


def test_qa_failure_gets_one_revision_then_a_human(monkeypatch):
    bad = {"policy_compliant": False, "grounded": True, "tone_ok": True, "issues": ["wrong window"]}
    state, paused, _, _, calls = run(monkeypatch, "eve@embercoffee.example", {"action": "none"}, qa=bad)
    assert calls["resolution"] == 2 and paused and "qa_failed" in state["approval_reasons"]
