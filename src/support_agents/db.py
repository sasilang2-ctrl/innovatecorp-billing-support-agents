"""PostgreSQL access: one connection pool shared by the billing queries and LangGraph's checkpointer.

    uv run python -m support_agents.db      # create the tables and load the demo data (also resets)
"""
import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .config import DATABASE_URL, ROOT

# autocommit, dict rows and prepare_threshold=0 are what PostgresSaver requires of its connections.
pool = ConnectionPool(
    DATABASE_URL, min_size=1, max_size=10, open=True,
    kwargs={"autocommit": True, "row_factory": dict_row, "prepare_threshold": 0},
)


def query(sql: str, params: tuple = ()) -> list[dict]:
    """Run one SQL statement and return the rows as dicts. Values travel in params, never in the SQL text."""
    with pool.connection() as conn:
        return conn.execute(sql, params).fetchall()


def checkpointer() -> PostgresSaver:
    """Saves the graph's state after every node, so a paused ticket survives a restart."""
    saver = PostgresSaver(pool)
    saver.setup()  # creates the checkpoint tables on first use; does nothing afterwards
    return saver


def reset() -> None:
    """Recreate the billing and policy tables and load the demo data."""
    with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
        conn.execute((ROOT / "db" / "schema.sql").read_text())
        conn.execute((ROOT / "db" / "seed.sql").read_text())


if __name__ == "__main__":
    reset()
    print("Database ready:", ", ".join(
        f"{r['n']} {r['t']}" for r in query(
            "SELECT 'customers' t, count(*) n FROM customers UNION ALL SELECT 'invoices', count(*) FROM invoices "
            "UNION ALL SELECT 'policies', count(*) FROM policies")))
