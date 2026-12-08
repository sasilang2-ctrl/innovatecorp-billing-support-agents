"""The billing rules, tested against the real PostgreSQL database (start it with docker compose)."""
import pytest

from support_agents import billing, db
from support_agents.billing import BillingError


@pytest.fixture(autouse=True)
def fresh_data():
    db.reset()


def test_refund_rules():
    assert billing.issue_refund("t1", "C001", "INV-1002", 49.0)["amount"] == 49.0
    with pytest.raises(BillingError):  # already refunded
        billing.issue_refund("t1", "C001", "INV-1002", 49.0)
    with pytest.raises(BillingError):  # more than was paid
        billing.issue_refund("t1", "C005", "INV-5001", 190.0)
    with pytest.raises(BillingError):  # someone else's invoice
        billing.issue_refund("t1", "C005", "INV-2001", 10.0)
    with pytest.raises(BillingError):  # a failed invoice was never paid
        billing.issue_refund("t1", "C007", "INV-7002", 99.0)
    assert billing.ledger("t1") == [{"type": "refund", "customer_id": "C001", "invoice_id": "INV-1002", "amount": 49.0}]


def test_a_refund_is_stored_and_the_ledger_is_per_ticket():
    billing.issue_refund("t1", "C001", "INV-1002", 49.0)
    statuses = {i["id"]: i["status"] for i in billing.list_invoices("C001")}
    assert statuses == {"INV-1001": "paid", "INV-1002": "refunded"}
    assert billing.ledger("another-ticket") == []


def test_invoice_age_and_sla_credit():
    assert {i["id"]: i["age_days"] for i in billing.list_invoices("C006")} == {"INV-6001": 26}
    assert billing.sla_credit_due("C002") == 9.90   # Business annual: 1188 / 12 * 10%
    assert billing.sla_credit_due("C001") == 0.0    # Pro has no SLA


def test_policy_search_finds_the_right_section():
    assert billing.search_policies("duplicate charge refund")[0]["id"] == "POL-REF-3"
    assert "POL-SLA-1" in [p["id"] for p in billing.search_policies("which plans are eligible for SLA service credits")]
    assert billing.search_policies("the of and") == []
    assert [p["id"] for p in billing.standing_policies()][0] == "POL-ESC-1"
