"""Local demo UI: pick a ticket, watch the agents work, and act as the human reviewer.

    uv run python -m support_agents.web          # then open the printed URL

A demo console, not a production service. It binds to 127.0.0.1 only, requires a random
per-process token on every API call, and keeps the on-screen event feed in memory (the graph's
state itself is in PostgreSQL). It uses only the standard library, so there is no web framework.
"""
import json
import secrets
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import config  # loads the environment before LangChain is imported
from langgraph.types import Command

from . import billing, db
from .graph import build_graph

HOST, PORT = "127.0.0.1", 8766
TOKEN = secrets.token_urlsafe(24)
MAX_BODY = 20_000
GRAPH = build_graph(db.checkpointer())
RUNS: dict[str, dict] = {}  # thread_id -> {"events": [...], "status": running|waiting|done|error}
LOCK = threading.Lock()
PAGE = (Path(__file__).parent / "web.html").read_text()
DATASET = config.ROOT / "evals" / "dataset.jsonl"


def _examples() -> list[dict]:
    """The test tickets from the evaluation dataset, each with its category, for the ticket list."""
    rows = [json.loads(line) for line in DATASET.read_text().splitlines() if line.strip()]
    return [{**r["inputs"]["ticket"], "category": r["metadata"]["category"]} for r in rows]


def _drive(thread_id: str, payload) -> None:
    """Run the graph until it finishes or pauses, recording each node's update as an event."""
    run = RUNS[thread_id]
    cfg = {"configurable": {"thread_id": thread_id}, "run_name": f"ticket {run['ticket_id']}", "tags": ["web-ui"]}
    try:
        paused = False
        for chunk in GRAPH.stream(payload, cfg, stream_mode="updates"):
            for node, update in chunk.items():
                if node == "__interrupt__":
                    paused = True
                    event = {"node": "human_review_request", "data": update[0].value}
                else:
                    event = {"node": node, "data": update or {}}
                with LOCK:
                    run["events"].append(event)
        with LOCK:
            if paused:
                run["status"] = "waiting"
            else:
                run["events"].append({"node": "ledger", "data": billing.ledger(thread_id)})
                run["status"] = "done"
    except Exception:  # the detail goes to the server log and the LangSmith trace, not the browser
        import traceback

        traceback.print_exc()
        with LOCK:
            run["events"].append({"node": "error", "data": "The run failed. See the server log."})
            run["status"] = "error"


def _start(thread_id: str, payload) -> None:
    """Run _drive on a background thread so the HTTP request returns immediately."""
    threading.Thread(target=_drive, args=(thread_id, payload), daemon=True).start()


def _clean_ticket(raw: dict) -> dict:
    """Validate a ticket sent by the browser: required text fields with length limits."""
    def field(name: str, limit: int) -> str:
        value = raw.get(name, "")
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise ValueError(name)
        return value.strip()

    return {"id": str(raw.get("id") or "WEB")[:20], "from_email": field("from_email", 200),
            "subject": field("subject", 300), "body": field("body", 5000)}


class Handler(BaseHTTPRequestHandler):
    """The HTTP endpoints: the page, the ticket list, starting a run, polling it, and the review decision."""
    def _send(self, code: int, body, content_type: str = "application/json") -> None:
        """Send a JSON or text response with no-cache and content-security headers."""
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; script-src 'unsafe-inline'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(data)

    def _authorised(self) -> bool:
        """True if the request carries this process's token."""
        return secrets.compare_digest(self.headers.get("X-Demo-Token", ""), TOKEN)

    def do_GET(self) -> None:  # noqa: N802
        """Serve the page, the ticket list, or the events of a run since a given position."""
        path, _, query = self.path.partition("?")
        if path == "/":
            # The token is handed to the page only when the URL carries it, so another local
            # page cannot obtain it by fetching "/".
            supplied = dict(p.split("=", 1) for p in query.split("&") if "=" in p).get("t", "")
            if not secrets.compare_digest(supplied, TOKEN):
                return self._send(403, "Open the full URL printed in the terminal, including ?t=...", "text/plain")
            return self._send(200, PAGE.replace("__TOKEN__", TOKEN), "text/html")
        if not self._authorised():
            return self._send(401, {"error": "unauthorised"})
        if path == "/api/examples":
            return self._send(200, _examples())
        if path == "/api/run":
            params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
            run = RUNS.get(params.get("thread", ""))
            if run is None:
                return self._send(404, {"error": "not found"})
            try:
                since = max(0, int(params.get("since", "0")))
            except ValueError:
                return self._send(400, {"error": "bad request"})
            with LOCK:
                return self._send(200, {"status": run["status"], "events": run["events"][since:]})
        self._send(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        """Start a run for a ticket, or resume a waiting run with the reviewer's decision."""
        if not self._authorised():
            return self._send(401, {"error": "unauthorised"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BODY:
                raise ValueError("length")
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError("body")
        except (ValueError, json.JSONDecodeError):
            return self._send(400, {"error": "bad request"})

        if self.path == "/api/run":
            try:
                ticket = _clean_ticket(body.get("ticket") or {})
            except ValueError:
                return self._send(400, {"error": "ticket needs from_email, subject and body"})
            with LOCK:
                if sum(r["status"] == "running" for r in RUNS.values()) >= 3:
                    return self._send(429, {"error": "too many runs in progress"})
                thread_id = str(uuid.uuid4())
                RUNS[thread_id] = {"events": [], "status": "running", "ticket_id": ticket["id"]}
            _start(thread_id, {"ticket": ticket})
            return self._send(200, {"thread": thread_id})

        if self.path == "/api/review":
            run = RUNS.get(str(body.get("thread", "")))
            decision = body.get("decision")
            if run is None or decision not in ("approve", "edit", "reject"):
                return self._send(400, {"error": "bad request"})
            resume = {"decision": decision}
            if decision == "edit":
                try:
                    resume["amount"] = round(float(body["amount"]), 2)
                    if not 0 < resume["amount"] < 1_000_000:
                        raise ValueError
                except (KeyError, TypeError, ValueError):
                    return self._send(400, {"error": "edit needs a positive amount"})
            with LOCK:
                if run["status"] != "waiting":
                    return self._send(409, {"error": "run is not waiting for review"})
                run["status"] = "running"
                run["events"].append({"node": "human_decision", "data": resume})
            _start(str(body["thread"]), Command(resume=resume))
            return self._send(200, {"ok": True})
        self._send(404, {"error": "not found"})

    def log_message(self, fmt, *args) -> None:  # keep the terminal quiet; never log headers
        pass


def main() -> None:
    """Start the server and print the address to open, including the token."""
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"InnovateCorp Support Desk: http://{HOST}:{PORT}/?t={TOKEN}\nCtrl+C to stop.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
