import argparse
from dataclasses import asdict
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from typing import Any

from examples.llm_gateway import control, demo, diagnosis, rollout, store, watchdog


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--control-db", type=Path, help="Separate SQLite file for the test gateway")
    commands = parser.add_subparsers(dest="rollout_command", required=True)
    setup = commands.add_parser("init", help="Create an authorized route in the test gateway")
    setup.add_argument("--weight-a", type=int, default=80)
    setup.add_argument("--candidate-weight-a", type=int, default=40)
    setup.add_argument("--cost-budget", type=int, default=165)
    plan = commands.add_parser("plan", help="Replay a diagnosed incident and persist the candidate")
    plan.add_argument("--incident", type=int, required=True)
    plan.add_argument("--at", type=int, help="Rehearsal clock for evidence validation")
    worker = commands.add_parser("run", help="Plan and advance authorized rollouts")
    worker.add_argument("--once", action="store_true")
    worker.add_argument("--interval", type=int, default=5)
    worker.add_argument("--at", type=int, help="Rehearsal clock for a single tick")
    watchdog.add_agent_arguments(worker)
    probe = commands.add_parser("probe", help="Record a paired simulated traffic sample")
    probe.add_argument("--at", type=int)
    probe.add_argument("--regression", action="store_true")
    probe.add_argument("--samples", type=int, default=100)
    for command in (setup, probe):
        command.add_argument("--project", required=True)
        command.add_argument("--route", required=True)
    show = commands.add_parser("show", help="Show rollout and test gateway configuration")
    show.add_argument("--project", required=True)
    show.add_argument("--route", required=True)
    show.add_argument("--request-id")
    show.add_argument("--at", type=int)
    show.add_argument("--limit", type=int, default=20)
    show.add_argument("--offset", type=int, default=0)
    simulation = commands.add_parser("demo", help="Run a complete rollout in temporary databases")
    simulation.add_argument("--scenario", choices=["healthy", "regression", "timeout"], default="healthy")


def rehearse(scenario: str) -> dict[str, Any]:
    now = 1_800_000_000
    with TemporaryDirectory(prefix="gateway-rollout-") as directory:
        database = Path(directory) / "operations.sqlite"
        control_db = Path(directory) / "gateway.sqlite"
        store.initialize(database)
        control.initialize(control_db)
        demo.seed(database, now, multi_project=True)
        store.scan(database, now)
        incident = store.claim(database, now, lease_seconds=120)
        assert incident is not None
        store.finish(database, incident, diagnosis.rules_report(database, incident, "Rollout rehearsal"), now=now)
        project_id, route_id = incident["project_id"], incident["route_id"]
        control.set_up_route(control_db, project_id, route_id)
        change = rollout.plan(database, control_db, incident["id"], now=now)
        history = [change["status"]]
        rollout.step(database, control_db, change["id"], now)
        active = control.route(control_db, project_id, route_id)
        history.append(rollout.list_changes(database)[0]["status"])

        if scenario == "timeout":
            now += control.CANARY_SECONDS
        else:
            now += 1
            control.capture_probe(control_db, project_id, route_id, now, regression=scenario == "regression")
        rollout.step(database, control_db, change["id"], now)
        history.append(rollout.list_changes(database)[0]["status"])
        rollout.step(database, control_db, change["id"], now + 1)
        change = rollout.list_changes(database)[0]
        history.append(change["status"])
        final = control.route(control_db, project_id, route_id)
        return {
            "scenario": scenario, "states": history, "change": change,
            "canary": {"percent": control.CANARY_PERCENT, "version": active.version},
            "final_route": asdict(final),
        }


def run(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    command = args.rollout_command
    if command == "demo":
        print(json.dumps(rehearse(args.scenario), indent=2))
        return
    if args.db is None or args.control_db is None or args.db.resolve() == args.control_db.resolve():
        parser.error("Provide --db and a different --control-db")
    if command == "run" and (args.interval < 1 or (args.at is not None and not args.once)):
        parser.error("Use a positive interval and provide --at only with --once")
    if command == "show" and (args.limit < 1 or args.offset < 0):
        parser.error("Use a positive --limit and a non-negative --offset")

    store.initialize(args.db, create=not args.existing_db)
    control.initialize(args.control_db, create=not args.existing_db)
    try:
        if command == "run":
            with watchdog.agent_metrics(args.metrics_host, args.metrics_port) as mark_progress:
                while True:
                    changes = rollout.run_once(args.db, args.control_db, args.at)
                    mark_progress()
                    if changes or args.once:
                        print(json.dumps(changes), flush=True)
                    if args.once:
                        return
                    time.sleep(args.interval)
        if command == "plan":
            result = rollout.plan(args.db, args.control_db, args.incident, now=args.at)
        elif command == "probe":
            result = asdict(control.capture_probe(
                args.control_db, args.project, args.route,
                args.at if args.at is not None else int(time.time()),
                regression=args.regression, samples=args.samples,
            ))
        else:
            if command == "init":
                control.set_up_route(
                    args.control_db, args.project, args.route, weight_a=args.weight_a,
                    authorized_weight_a=args.candidate_weight_a, cost_budget=args.cost_budget,
                )
            current = control.route(args.control_db, args.project, args.route)
            result = {"route": asdict(current)}
            if command == "show":
                result["rollouts"] = rollout.route_changes(
                    args.db, args.project, args.route, limit=args.limit, offset=args.offset,
                )
                if args.request_id is not None:
                    now = args.at if args.at is not None else int(time.time())
                    result["effective_weight_a"] = current.weight_for_request(args.request_id, now)
    except ValueError as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2))
