"""The billing system of record and the policy knowledge base, both in PostgreSQL.

Read functions are given to the research agent as tools. Write functions are called only by the
`execute` node, after the approval gate, never by a model. Every write adds a row to `ledger`.
"""
from .config import TODAY
from .db import pool, query


class BillingError(Exception):
    """A write was refused by a billing rule, for example refunding an invoice that is not paid."""
    pass


# ---- reads -----------------------------------------------------------------------
def get_customer(email: str) -> dict | None:
    """The customer with this email address, or None if there is no account."""
    rows = query("SELECT id, company, email, plan, billing_cycle, status FROM customers WHERE lower(email) = lower(%s)",
                 (email.strip(),))
    return rows[0] if rows else None


def list_invoices(customer_id: str) -> list[dict]:
    """A customer's invoices, newest first, each with its age in days as of config.TODAY."""
    return query(
        "SELECT id, charged_on::text AS date, amount::float8 AS amount, status, description, "
        "       (%s::date - charged_on) AS age_days "
        "FROM invoices WHERE customer_id = %s ORDER BY charged_on DESC, id",
        (TODAY, customer_id))


def list_incidents() -> list[dict]:
    """All recorded service incidents, with downtime in minutes."""
    return query("SELECT id, occurred_on::text AS date, title, downtime_minutes, status, confirmed FROM incidents")


def sla_credit_due(customer_id: str) -> float:
    """The most an SLA credit can be for this customer (POL-SLA-1, POL-SLA-2).

    Zero unless the plan has an SLA and a confirmed incident ran over 60 minutes. Otherwise 10% of
    the monthly fee, taken from the latest subscription invoice (an annual fee is divided by 12).
    """
    rows = query(
        "SELECT c.billing_cycle, i.amount::float8 AS fee "
        "FROM customers c JOIN invoices i ON i.customer_id = c.id "
        "WHERE c.id = %s AND c.plan IN ('Business', 'Enterprise') "
        "  AND i.status IN ('paid', 'refunded') AND i.description NOT LIKE 'Proration%%' "
        "  AND EXISTS (SELECT 1 FROM incidents WHERE confirmed AND downtime_minutes > 60) "
        "ORDER BY i.charged_on DESC LIMIT 1",
        (customer_id,))
    if not rows:
        return 0.0
    monthly = rows[0]["fee"] / 12 if rows[0]["billing_cycle"] == "annual" else rows[0]["fee"]
    return round(monthly * 0.10, 2)


def ledger(thread_id: str) -> list[dict]:
    """What one ticket run actually changed."""
    rows = query("SELECT type, customer_id, invoice_id, amount::float8 AS amount, note FROM ledger WHERE thread_id = %s ORDER BY id",
                 (thread_id,))
    return [{k: v for k, v in r.items() if v is not None} for r in rows]


# ---- policy search -------------------------------------------------------------------
def search_policies(text: str, k: int = 4) -> list[dict]:
    """Full-text search over the policy sections, best match first. Any query word may match."""
    return query(
        "SELECT p.id, p.title, p.body AS text "
        "FROM policies p, to_tsquery('english', replace(plainto_tsquery('english', %s)::text, '&', '|')) q "
        "WHERE p.search @@ q ORDER BY ts_rank(p.search, q) DESC, p.id LIMIT %s",
        (text, k))


def standing_policies() -> list[dict]:
    """Escalation, identity and confidentiality rules, which apply to every ticket."""
    return query("SELECT id, title, body AS text FROM policies WHERE id LIKE 'POL-ESC-%%' ORDER BY id")


# ---- writes (execute node only) ----------------------------------------------------------
def _record(conn, thread_id: str, kind: str, customer_id: str | None, invoice_id=None, amount=None, note=None) -> dict:
    """Add one row to the ledger and return it as a dict without empty fields."""
    conn.execute("INSERT INTO ledger (thread_id, type, customer_id, invoice_id, amount, note) VALUES (%s, %s, %s, %s, %s, %s)",
                 (thread_id, kind, customer_id, invoice_id, amount, note))
    entry = {"type": kind, "customer_id": customer_id, "invoice_id": invoice_id, "amount": amount, "note": note}
    return {k: v for k, v in entry.items() if v is not None}


def issue_refund(thread_id: str, customer_id: str, invoice_id: str, amount: float) -> dict:
    """Refund one paid invoice. The row is locked, so two requests can never refund it twice."""
    amount = round(amount, 2)
    with pool.connection() as conn, conn.transaction():
        rows = conn.execute("SELECT amount::float8 AS amount, status FROM invoices WHERE id = %s AND customer_id = %s FOR UPDATE",
                            (invoice_id, customer_id)).fetchall()
        if not rows:
            raise BillingError(f"Invoice {invoice_id} does not belong to customer {customer_id}")
        if rows[0]["status"] != "paid":
            raise BillingError(f"Invoice {invoice_id} is {rows[0]['status']}, not refundable")
        if not 0 < amount <= rows[0]["amount"]:
            raise BillingError(f"Refund {amount} is not within the invoice amount {rows[0]['amount']}")
        conn.execute("UPDATE invoices SET status = 'refunded' WHERE id = %s", (invoice_id,))
        return _record(conn, thread_id, "refund", customer_id, invoice_id=invoice_id, amount=amount)


def apply_credit(thread_id: str, customer_id: str, amount: float, reason: str) -> dict:
    """Record an account credit. The approval gate has already checked the amount against the SLA rules."""
    if amount <= 0:
        raise BillingError("Credit must be positive")
    with pool.connection() as conn:
        return _record(conn, thread_id, "credit", customer_id, amount=round(amount, 2), note=reason)


def schedule_cancellation(thread_id: str, customer_id: str) -> dict:
    """Mark the subscription to end at the close of the current billing period."""
    with pool.connection() as conn, conn.transaction():
        conn.execute("UPDATE customers SET status = 'cancels_at_period_end' WHERE id = %s", (customer_id,))
        return _record(conn, thread_id, "cancellation_scheduled", customer_id)


def create_escalation(thread_id: str, customer_id: str | None, reasons: list[str]) -> dict:
    """Record that the ticket was handed to a person, with the reasons."""
    with pool.connection() as conn:
        return _record(conn, thread_id, "escalation", customer_id, note=", ".join(reasons))
