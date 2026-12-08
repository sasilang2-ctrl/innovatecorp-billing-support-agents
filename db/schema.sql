-- Billing system of record and policy knowledge base.
-- LangGraph's PostgresSaver creates and owns its own checkpoint tables in the same database.

DROP TABLE IF EXISTS ledger, invoices, incidents, policies, customers;

CREATE TABLE customers (
    id            text PRIMARY KEY,
    company       text NOT NULL,
    email         text NOT NULL UNIQUE,
    plan          text NOT NULL CHECK (plan IN ('Starter', 'Pro', 'Business', 'Enterprise')),
    billing_cycle text NOT NULL CHECK (billing_cycle IN ('monthly', 'annual')),
    status        text NOT NULL
);

CREATE TABLE invoices (
    id          text PRIMARY KEY,
    customer_id text NOT NULL REFERENCES customers (id),
    charged_on  date NOT NULL,
    amount      numeric(10, 2) NOT NULL CHECK (amount > 0),
    status      text NOT NULL CHECK (status IN ('paid', 'refunded', 'failed')),
    description text NOT NULL
);
CREATE INDEX ON invoices (customer_id);

CREATE TABLE incidents (
    id               text PRIMARY KEY,
    occurred_on      date NOT NULL,
    title            text NOT NULL,
    downtime_minutes integer NOT NULL,
    status           text NOT NULL,
    confirmed        boolean NOT NULL
);

-- Every write the agent system makes: the audit trail. thread_id ties a row to one ticket run.
CREATE TABLE ledger (
    id          bigserial PRIMARY KEY,
    created_at  timestamptz NOT NULL DEFAULT now(),
    thread_id   text NOT NULL,
    type        text NOT NULL CHECK (type IN ('refund', 'credit', 'cancellation_scheduled', 'escalation')),
    customer_id text REFERENCES customers (id),
    invoice_id  text REFERENCES invoices (id),
    amount      numeric(10, 2),
    note        text
);
CREATE INDEX ON ledger (thread_id);

-- Policy sections, searched with PostgreSQL full-text search. Title words count more than body words.
CREATE TABLE policies (
    id     text PRIMARY KEY,
    title  text NOT NULL,
    body   text NOT NULL,
    search tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector('english', title), 'A') || setweight(to_tsvector('english', body), 'B')
    ) STORED
);
CREATE INDEX ON policies USING gin (search);
