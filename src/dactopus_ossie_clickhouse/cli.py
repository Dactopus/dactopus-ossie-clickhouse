"""Command-line entry point."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from decimal import Decimal

import yaml
from clickhouse_connect.driver.exceptions import ClickHouseError

from dactopus_ossie_clickhouse._vendor.ossie import OssieSemanticModel
from dactopus_ossie_clickhouse.access import Policy
from dactopus_ossie_clickhouse.executor import Executor, connect
from dactopus_ossie_clickhouse.model import ModelError, all_metrics, join_problems, load_model
from dactopus_ossie_clickhouse.planner import (
    PlanError,
    Planner,
    Query,
    unanswerable_metrics,
    unmappable_sources,
)
from dactopus_ossie_clickhouse.translate import untranslatable

ZONE_HELP = (
    "IANA time zone of today and of times without an offset, replacing the model's "
    "(default $OSSIE_CLICKHOUSE_TIME_ZONE)"
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dactopus-ossie-clickhouse")
    sub = parser.add_subparsers(dest="command", required=True)
    v = sub.add_parser("validate", help="check an Ossie model")
    v.add_argument("model", nargs="+", help="YAML or JSON Ossie files, read as one model")
    v.add_argument("--url", help="also check the model against this ClickHouse")
    v.add_argument("--time-zone", help=ZONE_HELP)
    for name, help_ in (("sql", "build the ClickHouse SQL for a semantic query"),
                        ("query", "run a semantic query and print the rows")):  # fmt: skip
        s = sub.add_parser(name, help=help_)
        s.add_argument("model", nargs="+", help="YAML or JSON Ossie files, read as one model")
        s.add_argument(
            "-m",
            "--metric",
            action="append",
            default=[],
            help="metric name, or an expression over metric names with a name for its column, "
            '"100 * returns / sales AS return_pct" (operands: metric names and numbers; '
            "operators: + - * / and parentheses; the name works in -o and -f). A filter of "
            "the question applies to every part; for a share of a subset, or one metric over "
            'two periods, put the condition on the part: "customer_count FILTER (WHERE '
            'customer.c_birth_year > 1980) / customer_count AS share"',
        )
        s.add_argument("-d", "--dimension", action="append", default=[], help="dataset.field")
        s.add_argument(
            "-f",
            "--filter",
            action="append",
            default=[],
            help="condition over dataset.field or a metric name",
        )
        s.add_argument("-o", "--order", action="append", default=[], help="name or 'name desc'")
        s.add_argument("-l", "--limit", type=int)
        s.add_argument("--url", help="ClickHouse HTTP URL (default $OSSIE_CLICKHOUSE_URL)")
        s.add_argument("--time-zone", help=ZONE_HELP)
        s.add_argument("--policy", help="YAML file hiding objects per ClickHouse user or role")
    sub.choices["query"].add_argument(
        "--json", action="store_true", help="JSON rows instead of TSV"
    )
    sv = sub.add_parser("serve", help="run the MCP server over stdio (needs the [mcp] extra)")
    sv.add_argument("model", nargs="+", help="YAML or JSON Ossie files, read as one model")
    sv.add_argument("--url", help="ClickHouse HTTP URL (default $OSSIE_CLICKHOUSE_URL)")
    sv.add_argument("--time-zone", help=ZONE_HELP)
    sv.add_argument("--policy", help="YAML file hiding objects per ClickHouse user or role")
    return parser


def main(argv: list[str] | None = None) -> int:
    # clickhouse-connect logs a connection failure before raising it; the error line
    # below is enough. A NullHandler keeps the unconfigured-logging fallback quiet.
    logging.getLogger("clickhouse_connect").addHandler(logging.NullHandler())
    args = _parser().parse_args(argv)
    try:
        return _run(args)
    except ModelError as e:
        for p in e.problems:
            print(f"error: {p}", file=sys.stderr)
        print(f"{_names(args)}: {len(e.problems)} problem(s)", file=sys.stderr)
        return 1
    # PlanError for the question; ClickHouseError for a server that is down, refuses the
    # credentials or the query; the rest for a policy file that is missing or malformed,
    # and for `serve` without the [mcp] extra. None of them deserves a traceback.
    except (PlanError, ClickHouseError, OSError, ValueError, yaml.YAMLError, ImportError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


def _names(args: argparse.Namespace) -> str:
    return ", ".join(args.model)


def _load(args: argparse.Namespace) -> OssieSemanticModel:
    # The deployment's zone: its data was built there, whatever a shared model names.
    # An empty variable is unset; an empty --time-zone is a wrong name, refused.
    zone = args.time_zone
    if zone is None:
        zone = os.environ.get("OSSIE_CLICKHOUSE_TIME_ZONE") or None
    return load_model(*args.model, time_zone=zone)


def _run(args: argparse.Namespace) -> int:
    policy = Policy.load(args.policy) if getattr(args, "policy", None) else None

    if args.command == "serve":
        from dactopus_ossie_clickhouse.mcp_server import build_server

        model = _load(args)
        server = build_server(model, lambda: connect(args.url), policy)
        # stderr: stdout carries the protocol.
        print(
            f"dactopus-ossie-clickhouse: model {model.name!r} on {server.location}", file=sys.stderr
        )
        # The agent is never told (a hidden object is invisible to its user), so a
        # model ahead of its tables would be served short without a word.
        withheld = {
            cause: ", ".join(f"{n} {kind if n > 1 else kind[:-1]}" for kind, n in kinds.items())
            for cause, kinds in server.withheld.items()
        }
        if "database" in withheld:
            print(
                f"dactopus-ossie-clickhouse: not served to {server.user!r}: "
                f"{withheld['database']} of the model (a table, column or function the "
                "database lacks or does not grant, an expression that does not translate, or a "
                "source this executor cannot read as a ClickHouse table). "
                "`validate --url` lists them. The tables are read once, at start: restart "
                "after they change.",
                file=sys.stderr,
            )
        if "policy" in withheld:
            print(
                f"dactopus-ossie-clickhouse: hidden from {server.user!r} by the policy: "
                f"{withheld['policy']} of the model",
                file=sys.stderr,
            )
        server.run()  # stdio
        return 0

    if args.command in ("sql", "query"):
        model = _load(args)
        q = Query(
            tuple(args.metric),
            tuple(args.dimension),
            tuple(args.filter),
            tuple(args.order),
            args.limit,
        )
        if args.command == "sql" and not args.url:
            print(Planner(model).sql(q, pretty=True))
            return 0
        ex = Executor(connect(args.url), model, policy)
        if args.command == "sql":
            print(ex.planner.sql(q, pretty=True))
            return 0
        r = ex.execute(q)
        if args.json:
            # A Decimal stays a JSON number, which scripts compare as one.
            rows = [
                {
                    c: raw if isinstance(raw, Decimal) else v
                    for c, raw, v in zip(r.columns, raw_row, shown, strict=True)
                }
                for raw_row, shown in zip(r.rows, r.shown_rows(), strict=True)
            ]
            print(
                json.dumps(rows, default=lambda v: float(v) if isinstance(v, Decimal) else str(v))
            )
        else:
            print("\t".join(r.columns))
            for row in r.shown_rows():
                print("\t".join("" if v is None else str(v) for v in row))
        if r.truncated:
            print(f"note: more rows than --limit {q.limit}", file=sys.stderr)
        return 0

    # validate
    doc = _load(args)
    ex = Executor(connect(args.url), doc) if args.url else None
    fields, metrics = (
        (ex.untranslatable_fields, ex.untranslatable_metrics) if ex else untranslatable(doc)
    )
    problems = [f"field {k}: {v}" for k, v in fields.items()]
    problems += [f"metric {k!r}: {v}" for k, v in metrics.items()]
    problems += join_problems(doc)
    if not ex:  # with a server, ex.check() names them with the rest of what it finds
        problems += [f"dataset {n!r}: {why}" for n, why in unmappable_sources(doc).items()]
    problems += [
        f"metric {k!r}: {v}"
        for k, v in unanswerable_metrics(doc, ex.catalog if ex else None).items()
    ]
    where = ""
    if ex:
        problems += ex.check()
        where = f" against {ex.location}"  # never args.url: it may carry the password
    for p in problems:
        print(f"error: {p}", file=sys.stderr)
    if problems:
        print(f"{_names(args)}: {len(problems)} problem(s){where}", file=sys.stderr)
        return 1
    n_fields = sum(len(d.fields or []) for d in doc.datasets)
    print(
        f"{_names(args)}: ok ({doc.name}, version {doc.version}, "
        f"{len(doc.datasets)} datasets, {n_fields} fields, "
        f"{len(doc.relationships or [])} relationships, {len(all_metrics(doc))} metrics){where}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
