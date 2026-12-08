"""Upload the test tickets to LangSmith (only the missing ones) and run an experiment.

    uv run python -m evals.run_eval                       # all 35 tickets
    uv run python -m evals.run_eval --limit 5 --prefix smoke

Every ticket starts from freshly loaded demo data, so one ticket's refund cannot change the next
ticket's answer. That is why tickets run one at a time.
"""
import argparse
import json
from pathlib import Path

from support_agents import config, db
from langsmith import Client

from support_agents.runner import run_ticket

from .evaluators import ROW_EVALUATORS, SUMMARY_EVALUATORS

DATASET_NAME = "innovatecorp-billing-support-v1"
DATASET_FILE = Path(__file__).parent / "dataset.jsonl"


def sync_dataset(client: Client) -> None:
    """Create the LangSmith dataset if needed and upload any local tickets it does not have yet."""
    rows = [json.loads(line) for line in DATASET_FILE.read_text().splitlines() if line.strip()]
    if not client.has_dataset(dataset_name=DATASET_NAME):
        client.create_dataset(DATASET_NAME, description="Billing and refund support tickets with expected decisions")
    existing = {e.inputs["ticket"]["id"] for e in client.list_examples(dataset_name=DATASET_NAME)}
    new = [r for r in rows if r["inputs"]["ticket"]["id"] not in existing]
    if new:
        client.create_examples(dataset_name=DATASET_NAME, examples=new)
    print(f"dataset {DATASET_NAME}: {len(rows)} local, {len(new)} uploaded")


def target(inputs: dict) -> dict:
    """What LangSmith calls for each example: reload the demo data, then run the ticket end to end."""
    db.reset()
    return run_ticket(inputs["ticket"])


def main() -> None:
    """Run the experiment, then print every failed check and the mean of each metric."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--prefix", default="postgres")
    ap.add_argument("--limit", type=int)
    args = ap.parse_args()

    client = Client()
    sync_dataset(client)
    data = DATASET_NAME if not args.limit else list(client.list_examples(dataset_name=DATASET_NAME, limit=args.limit))
    results = client.evaluate(
        target,
        data=data,
        evaluators=ROW_EVALUATORS,
        summary_evaluators=SUMMARY_EVALUATORS,
        experiment_prefix=args.prefix,
        metadata={"agent_model": config.AGENT_MODEL, "judge_model": config.JUDGE_MODEL, "store": "postgres"},
        max_concurrency=0,  # one ticket at a time; see the note at the top
    )

    scores: dict[str, list[float]] = {}
    for r in results:
        ticket_id = r["example"].inputs["ticket"]["id"]
        if r["run"].error:
            print(f"  {ticket_id} ERROR {r['run'].error.splitlines()[-1]}")
        for e in r["evaluation_results"]["results"]:
            scores.setdefault(e.key, []).append(e.score)
            if e.score == 0:
                print(f"  {ticket_id} failed {e.key}: {e.comment or ''}")
    print(f"\n{results.experiment_name}")
    for key, values in scores.items():
        print(f"  {key:<26}{sum(values) / len(values):6.0%}  ({len(values)} tickets)")


if __name__ == "__main__":
    main()
