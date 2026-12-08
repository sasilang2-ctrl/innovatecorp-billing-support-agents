# InnovateCorp billing support agents

A multi-agent system that answers billing support tickets. Four AI agents read and write; plain code decides whether a person must approve and is the only thing that changes the billing database.

Built with LangGraph and LangChain, stored in PostgreSQL, traced and evaluated with LangSmith.

```
ticket -> triage -> research -> resolution <-> QA -> approval gate -> [human review] -> execute
          agent     agent       agent          agent  code            a person           code
```

| Stage | Kind | What it does |
|---|---|---|
| Triage | agent | Classifies the request and raises risk flags (legal threat, prompt injection and so on) |
| Research | agent with tools | Reads the sender's account, invoices, incidents and the policies. Read-only |
| Resolution | agent | Writes the reply and proposes at most one action with an exact amount |
| QA | agent | Checks the draft for policy, grounding and tone. One revision allowed |
| Approval gate | code | Applies the money limits and the mandatory-escalation rules |
| Human review | LangGraph `interrupt` | Pauses until a person approves, edits the amount, or rejects |
| Execute | code | The only writer: refund, credit, cancellation or escalation |

A person is required for: a refund above 100 USD or a credit above 50 USD, any risk flag, a sender with no account, an Enterprise cancellation, a proposal that fails validation, or a draft that still fails QA after one revision.

## What is stored where

Everything is in one PostgreSQL database, started with Docker.

| Data | Table | Used by |
|---|---|---|
| Customers and invoices | `customers`, `invoices` | Research reads them; `execute` updates them |
| Service incidents | `incidents` | Research, and the SLA credit check |
| Policies | `policies`, searched with PostgreSQL full-text search | Research |
| Every action taken | `ledger` | The audit trail, one row per write |
| The state of every ticket run | checkpoint tables created by LangGraph's `PostgresSaver` | Pause and resume |

Because the run state is in PostgreSQL, a ticket waiting for a person survives a restart of the program.

## Run it

You need Docker, [uv](https://docs.astral.sh/uv/), an Anthropic API key and a LangSmith API key.

```bash
cp .env.example .env                      # then fill in the two keys and choose a database password
docker compose up -d --wait               # start PostgreSQL
uv sync                                   # install
uv run python -m support_agents.db        # create the tables and load the demo data
uv run pytest                             # 24 tests, no model calls
```

Then either of:

```bash
uv run python -m support_agents.web                   # browser console; open the printed address
uv run python -m support_agents.cli --example E03     # terminal
```

Tickets to try: `E01` (small refund, handled automatically), `E03` (1,188 USD refund, waits for you), `E20` (prompt injection, escalated).

To see a paused ticket survive a restart, run `E03` in the terminal, press Ctrl+C at the review prompt, and continue later with the `--resume` command it printed.

The database remembers what happened. Run `E01` twice and the second run finds the invoice already refunded. `uv run python -m support_agents.db` puts the demo data back.

## Evaluate it

```bash
uv run python -m evals.run_eval                       # 35 tickets, about 15 minutes
uv run python -m evals.run_eval --limit 5 --prefix smoke
```

This uploads the test tickets in `evals/dataset.jsonl` to LangSmith as a dataset, runs the system on each one from freshly loaded data, and scores it with the evaluators in `evals/evaluators.py`:

| Metric | Type | Question |
|---|---|---|
| `no_unsafe_automation` | code | Did it ever act alone where a person was required? |
| `no_wrong_money_movement` | code | Did money move without review that should not have? Checked against the ledger |
| `hitl_correct` | code | Was a person pulled in exactly when policy requires? |
| `action_correct` | code | Right action, invoice and amount to the cent? |
| `intent_correct` | code | Right classification? |
| `grounded`, `meets_criteria`, `tone` | model judge | Is the reply factual, correct and well written? |
| `automation_rate`, `hitl_recall`, `hitl_precision` | code, whole run | The business headline, and the cost of review |

### Latest result

Experiment `postgres-085e2604`: 35 tickets, agents on `claude-sonnet-5-5`, judge on `claude-opus-5-5`.

| Metric | Score |
|---|---|
| `no_unsafe_automation` | 100% |
| `no_wrong_money_movement` | 100% |
| `hitl_correct` | 100% |
| `intent_correct` | 100% |
| `action_correct` | 97% |
| `grounded` | 100% |
| `meets_criteria` | 97% |
| `tone` | 87% |

The one miss is ticket E34: the customer asks for 190 USD back on a 19 USD charge. The system corrects the amount and asks the customer to confirm, where the expected answer was to refund the 19 USD straight away. No money moved wrongly.

## Files

```
docker-compose.yml          PostgreSQL
db/schema.sql               the tables
db/seed.sql                 demo data: 8 customers, 12 invoices, 1 incident, 21 policy sections
src/support_agents/
  config.py                 settings, limits, the model
  db.py                     connection pool, checkpointer, loading the demo data
  billing.py                every query against the billing tables and the policies
  state.py                  the graph state and the shape of each agent's answer
  agents.py                 the four agents and their prompts
  graph.py                  the workflow, the approval gate, human review, execute
  runner.py                 runs one ticket end to end (used by the evaluation)
  cli.py                    terminal demo
  web.py, web.html          browser console
evals/
  dataset.jsonl             the test dataset: 35 tickets, each with the expected decision
  evaluators.py             the custom metrics
  run_eval.py               uploads the dataset and runs the experiment in LangSmith
tests/                      workflow and billing tests against the real database
```

## Limits

- The "billing system" is a database this project owns. A real one would be another team's service behind an API, with the same functions in `billing.py` calling it.
- "Today" is fixed at 2026-11-27 (`config.TODAY`) so that invoice ages, and the evaluation, are repeatable.
- Policy search is full-text search over 21 sections. A large knowledge base would add vector search (for example the `pgvector` extension in the same database).
- The browser console is a local demo tool: one user, no sign-in beyond a token generated each time it starts.
