import argparse
import os

from app.domain.contracts import PROFILE


def parser():
    root = argparse.ArgumentParser(prog="python3 -m app", description=PROFILE["summary"])
    root.add_argument("--db", default=os.environ.get("CATALOG_DB", "data/catalog.sqlite3"),
                      help="SQLite state file")
    root.add_argument("--actor", default="local-operator")
    root.add_argument("--role", choices=("editor", "publisher", "viewer"), default="publisher")
    commands = root.add_subparsers(dest="command", required=True)
    for name, help_text in {
        "seed": "Load the local sample data", "profile": "Print fields and operation names",
        "demo": "Run the sample catalog and query cases", "status": "Check database and active generation",
        "releases": "Inspect release and policy history",
    }.items():
        commands.add_parser(name, help=help_text)
    search = commands.add_parser("search", help="Run a query from JSON")
    search.add_argument("input")
    search.add_argument("--observe", action="store_true")
    preview = commands.add_parser("preview", help="Preview a staged policy on a draft snapshot")
    preview.add_argument("input")
    for name in ("ingest", "stage", "publish", "rollback", "operate"):
        edit = commands.add_parser(name, help="Apply a versioned JSON change")
        edit.add_argument("input")
        edit.add_argument("--key", required=True, help="Retry key, unique per actor")
    responses = commands.add_parser("feedback", help="Record feedback on a visible result")
    responses.add_argument("input")
    metrics = commands.add_parser("measurements", help="Read indicators for a released version")
    metrics.add_argument("generation", type=int)
    changes = commands.add_parser("deltas", help="Page through staged change metadata")
    changes.add_argument("--after", type=int, default=0)
    changes.add_argument("--ceiling", type=int)
    changes.add_argument("--limit", type=int, default=25)
    events = commands.add_parser("audit", help="Read the mutation trail")
    events.add_argument("--after", type=int, default=0)
    ab_demo = commands.add_parser("ab-demo", help="Build the Simpson narrative dataset and publish its comparison")
    ab_report = commands.add_parser("ab-report", help="Read the published A/B comparison snapshot")
    ab_report.add_argument("--no", type=int, default=None)
    commands.add_parser("ab-reports", help="List published A/B comparison snapshots")
    ab_compare = commands.add_parser("ab-compare", help="Compute the A/B comparison from current raw data")
    ab_compare.add_argument("--bands", default=None, help="Optional JSON price-band list")
    ab_compare.add_argument("--min-sample", type=int, default=100)
    ab_publish = commands.add_parser("ab-publish", help="Materialize and atomically publish an A/B comparison")
    ab_publish.add_argument("--key", required=True, help="Retry key, unique per actor")
    ab_publish.add_argument("--expected", type=int, default=None, help="Expected current report number (CAS)")
    ab_publish.add_argument("--bands", default=None, help="Optional JSON price-band list")
    ab_publish.add_argument("--min-sample", type=int, default=100)
    ab_publish.add_argument("--note", default=None)
    ab_exposures = commands.add_parser("ab-exposures", help="Bulk register exposure events from JSON/JSONL")
    ab_exposures.add_argument("input")
    ab_exposures.add_argument("--key", required=True)
    ab_backfill = commands.add_parser("ab-backfill", help="Bulk backfill late feedback from JSON/JSONL")
    ab_backfill.add_argument("input")
    ab_backfill.add_argument("--key", required=True)
    ab_feedback = commands.add_parser("ab-feedback", help="Record one A/B selection feedback from JSON")
    ab_feedback.add_argument("input")
    serve = commands.add_parser("serve", help="Start the standard-library HTTP service")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", default=8000, type=int)
    serve.add_argument("--seed", action="store_true")
    return root
