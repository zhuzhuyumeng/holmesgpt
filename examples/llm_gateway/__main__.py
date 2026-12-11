import argparse
from collections.abc import Callable
import json
from pathlib import Path
import time

import uvicorn

from examples.llm_gateway import budget, demo, diagnosis, oncall, replay, rollout_cli, store, watchdog


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the LLM gateway diagnostics demo")
    parser.add_argument("--db", type=Path, help="SQLite file for the demo")
    parser.add_argument("--existing-db", action="store_true", help="Open existing database files only")
    subparsers = parser.add_subparsers(dest="command", required=True)
    seed = subparsers.add_parser("seed", help="Record fixture gateway requests")
    seed.add_argument("--at", type=int, help="Fixture window end as Unix seconds")
    seed.add_argument("--multi-project", action="store_true", help="Seed two projects with the same route ID")
    serve = subparsers.add_parser("serve", help="Serve telemetry, evidence and budget endpoints")
    serve.add_argument("--port", type=int, default=8765)
    monitor = subparsers.add_parser("monitor", help="Scan request windows and open incidents")
    monitor.add_argument("--once", action="store_true", help="Run a single scan")
    monitor.add_argument("--at", type=int, help="Single scan window end as Unix seconds")
    monitor.add_argument("--interval", type=int, default=30, help="Seconds between scans")
    worker = subparsers.add_parser("worker", help="Investigate with local evidence and HolmesGPT")
    worker.add_argument("--holmes-url", default="http://127.0.0.1:5050")
    worker.add_argument("--holmes-first", action="store_true", help="Run the HolmesGPT investigation for every incident")
    worker.add_argument("--once", action="store_true", help="Drain the current pending queue")
    worker.add_argument("--interval", type=int, default=5, help="Seconds between queue checks")
    notify = subparsers.add_parser("notify", help="Deliver alerts independently of Holmes")
    notify.add_argument("--once", action="store_true", help="Drain the current notification queue")
    notify.add_argument("--interval", type=int, default=5, help="Seconds between queue checks")
    notify.add_argument("--webhook-url", help="On-call receiver URL. Default: emit JSON on stdout")
    for agent in (monitor, worker, notify):
        watchdog.add_agent_arguments(agent)
    health = subparsers.add_parser("watchdog", help="Expose read-only operational metrics")
    health.add_argument("--host", default="127.0.0.1")
    health.add_argument("--port", type=watchdog.port_number, default=9460)
    set_budget = subparsers.add_parser("set-budget", help="Set the token and model call limits for a project")
    set_budget.add_argument("--project", required=True)
    set_budget.add_argument("--incident-tokens", type=int, default=budget.Limits.incident_tokens)
    set_budget.add_argument("--incident-calls", type=int, default=budget.Limits.incident_calls)
    set_budget.add_argument("--daily-tokens", type=int, default=budget.Limits.daily_tokens)
    subparsers.add_parser("usage", help="Show used and reserved tokens per incident")
    subparsers.add_parser("incidents", help="Print stored incidents and investigation results")
    replay_parser = subparsers.add_parser("replay", help="Evaluate a candidate using mock providers")
    replay_parser.add_argument("--weight-a", type=int, required=True)
    replay_parser.add_argument("--cost-budget", type=int, default=165)
    rollout_parser = subparsers.add_parser("rollout", help="Rehearse versioned route changes")
    rollout_cli.add_arguments(rollout_parser)
    args = parser.parse_args()

    if args.command == "rollout":
        rollout_cli.run(args, rollout_parser)
        return
    if args.command == "replay":
        if not 0 <= args.weight_a <= 100 or args.cost_budget < 0:
            replay_parser.error("Use a weight of 0–100 and a non-negative cost budget")
        print(json.dumps(replay.compare(args.weight_a, args.cost_budget), indent=2))
        return
    if args.db is None:
        parser.error("--db is required for the database and HTTP commands")
    if args.command == "watchdog":
        watchdog.serve(args.db, args.host, args.port)
        return
    if args.command in {"monitor", "worker", "notify"} and args.interval < 1:
        parser.error("Use a positive interval")
    if args.command == "monitor" and args.at is not None and not args.once:
        monitor.error("Provide --at only with --once")
    if args.command == "set-budget" and min(args.incident_tokens, args.incident_calls, args.daily_tokens) < 1:
        set_budget.error("Budget limits must be positive")

    store.initialize(args.db, create=not args.existing_db)
    if args.command == "seed":
        end = args.at if args.at is not None else int(time.time())
        demo.seed(args.db, end, multi_project=args.multi_project)
        print(json.dumps({"window_start": end - 300, "window_end": end}))
    elif args.command == "serve":
        uvicorn.run(demo.create_app(args.db), host="127.0.0.1", port=args.port)
    elif args.command == "incidents":
        print(json.dumps(store.incidents(args.db), indent=2))
    elif args.command == "usage":
        print(json.dumps(budget.usage(args.db), indent=2))
    elif args.command == "set-budget":
        budget.set_limits(
            args.db, args.project,
            budget.Limits(args.incident_tokens, args.incident_calls, args.daily_tokens),
        )
    else:
        with watchdog.agent_metrics(args.metrics_host, args.metrics_port) as mark_progress:
            run_agent(args, mark_progress)


def run_agent(args: argparse.Namespace, mark_progress: Callable[[], None]) -> None:
    while True:
        if args.command == "monitor":
            end = args.at if args.at is not None else int(time.time())
            result = {"incidents_created": store.scan(args.db, end)}
        elif args.command == "worker":
            result = diagnosis.investigate_pending(
                args.db, args.holmes_url, prefer_rules=not args.holmes_first, on_progress=mark_progress,
            )
        else:
            result = oncall.notify_pending(args.db, args.webhook_url, on_progress=mark_progress)
        mark_progress()
        if args.once or any(result.values()):
            print(json.dumps(result), flush=True)
        if args.once:
            if result.get("investigation_errors") or result.get("notification_errors"):
                raise SystemExit(1)
            return
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
