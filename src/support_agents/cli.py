"""Terminal demo: run a ticket through the graph and act as the human reviewer.

    uv run python -m support_agents.cli --example E03
    uv run python -m support_agents.cli --email eve@embercoffee.example --subject "Refund" --body "..."
    uv run python -m support_agents.cli --resume THREAD_ID     # pick up a ticket that is waiting

A paused ticket is saved in PostgreSQL. Press Ctrl+C at the review prompt, close the terminal,
and --resume continues it later from exactly where it stopped.
"""
import argparse
import json
import uuid

from . import config  # loads the environment before LangChain is imported
from langgraph.types import Command

from . import billing, db
from .graph import build_graph

DATASET = config.ROOT / "evals" / "dataset.jsonl"


def load_example(example_id: str) -> dict:
    """The ticket with this id from the evaluation dataset."""
    for line in DATASET.read_text().splitlines():
        ticket = json.loads(line)["inputs"]["ticket"]
        if ticket["id"] == example_id:
            return ticket
    raise SystemExit(f"No example {example_id} in {DATASET}")


def show(node: str, update: dict) -> None:
    """Print one node's update in a readable form."""
    print(f"\n── {node} " + "─" * (60 - len(node)))
    if node == "triage":
        t = update["triage"]
        print(f"intent={t['intent']}  urgency={t['urgency']}  sentiment={t['sentiment']}  risk={t['risk_flags'] or '-'}")
    elif node == "research":
        print("looked at: " + ", ".join(e.split(":")[0] for e in update["evidence"]))
        print(update["findings"])
    elif node == "resolution":
        p = update["proposal"]
        print(f"action={p['action']}  invoice={p['invoice_id']}  amount={p['amount']}  refs={p['policy_refs']}")
        print(p["reply"])
    elif node == "qa":
        q = update["qa"]
        print(f"policy_compliant={q['policy_compliant']}  grounded={q['grounded']}  tone_ok={q['tone_ok']}")
        for issue in q["issues"]:
            print("  issue:", issue)
    elif node == "approval_gate":
        print("human review required:" if update["approval_reasons"] else "no review needed", update["approval_reasons"] or "")
    elif node == "execute":
        print(f"status={update['status']}  executed={update['executed_action']}")
        print("\nReply sent to customer:\n" + update["final_reply"])


def ask_reviewer(request: dict, thread_id: str) -> dict:
    """Show the paused case and read the reviewer's decision from the keyboard."""
    print("\n" + "=" * 64 + "\nHUMAN REVIEW REQUIRED:", ", ".join(request["reasons"]))
    p = request["proposal"]
    print(f"Proposed: {p['action']}  invoice={p['invoice_id']}  amount={p['amount']}\nRationale: {p['rationale']}")
    print(f"(To decide later: Ctrl+C now, then run with --resume {thread_id})")
    choice = input("[a]pprove / [e]dit amount / [r]eject > ").strip().lower()[:1]
    if choice == "e":
        return {"decision": "edit", "amount": float(input("new amount > "))}
    return {"decision": "reject" if choice == "r" else "approve"}


def main() -> None:
    """Run a new ticket, or resume a waiting one, pausing for review whenever the graph interrupts."""
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--example", help="ticket id from evals/dataset.jsonl, e.g. E03")
    ap.add_argument("--email")
    ap.add_argument("--subject", default="Support request")
    ap.add_argument("--body")
    ap.add_argument("--resume", metavar="THREAD_ID", help="continue a ticket that is waiting for review")
    args = ap.parse_args()

    graph = build_graph(db.checkpointer())
    thread_id = args.resume or str(uuid.uuid4())
    cfg = {"configurable": {"thread_id": thread_id}, "tags": ["cli"]}

    if args.resume:
        waiting = graph.get_state(cfg).interrupts
        if not waiting:
            raise SystemExit(f"Thread {thread_id} is not waiting for review.")
        step = Command(resume=ask_reviewer(waiting[0].value, thread_id))
    else:
        if args.example:
            ticket = load_example(args.example)
        elif args.email and args.body:
            ticket = {"id": "CLI", "from_email": args.email, "subject": args.subject, "body": args.body}
        else:
            ap.error("give --example, or --email and --body, or --resume")
        cfg["run_name"] = f"ticket {ticket['id']}"
        print(f"Ticket {ticket['id']} from {ticket['from_email']}: {ticket['subject']}\n{ticket['body']}")
        step = {"ticket": ticket}

    while step is not None:
        request = None
        for chunk in graph.stream(step, cfg, stream_mode="updates"):
            for node, update in chunk.items():
                if node == "__interrupt__":
                    request = update[0].value
                elif update:
                    show(node, update)
        step = Command(resume=ask_reviewer(request, thread_id)) if request else None
    print("\nBilling ledger for this ticket:", json.dumps(billing.ledger(thread_id)))


if __name__ == "__main__":
    main()
