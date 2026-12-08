"""Settings. Imported first by every entry point so the environment is loaded before LangChain."""
import os
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env")

# LangSmith tracing is switched on by these variables; there is no tracing code anywhere else.
os.environ.setdefault("LANGSMITH_ENDPOINT", "https://aws.api.smith.langchain.com")  # this account's region
os.environ.setdefault("LANGSMITH_TRACING", "true")
os.environ.setdefault("LANGSMITH_PROJECT", "innovatecorp-billing-support")

DATABASE_URL = os.environ.get("DATABASE_URL") or (
    f"postgresql://support:{os.environ.get('POSTGRES_PASSWORD', '')}@127.0.0.1:54329/support"
)

AGENT_MODEL = os.environ.get("AGENT_MODEL", "anthropic:claude-sonnet-5-5")
JUDGE_MODEL = os.environ.get("JUDGE_MODEL", "anthropic:claude-opus-5-5")

# Business limits from the policies (POL-REF-4, POL-SLA-3). Enforced in code, never by a model.
REFUND_AUTO_LIMIT = 100.00
CREDIT_AUTO_LIMIT = 50.00
MAX_REVISIONS = 1

# The demo data is dated around this day, so "today" is fixed to keep invoice ages, and therefore
# the evaluation, repeatable. A live system would use the real date.
TODAY = date(2026, 11, 27)


def chat_model(name: str = AGENT_MODEL):
    """A LangChain chat model for the given provider:model name, with a timeout and retries."""
    from langchain.chat_models import init_chat_model

    return init_chat_model(name, timeout=60, max_retries=6)
