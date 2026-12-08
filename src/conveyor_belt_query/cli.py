"""Command-line interface for conveyor_belt_query."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Sequence

from conveyor_belt_query.belt_engine import ConveyorBeltEngine
from conveyor_belt_query.cover_lexicon_hub import EditionNotFoundError, StaleEditionError


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="conveyor_belt_query.cli",
        description="Coal mine conveyor belt query rewriting & cover lexicon CLI",
    )
    parser.add_argument(
        "--db",
        default=os.environ.get("BELT_DB_PATH", ":memory:"),
        help="SQLite database path (default :memory:)",
    )
    parser.add_argument(
        "--config-dir",
        default=os.environ.get("BELT_CONFIG_DIR"),
        help="Optional configuration directory path",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run standard end-to-end operational demonstration")
    sub.add_parser("degraded", help="Run dirty-input and failure-mode degraded demonstration")

    rw = sub.add_parser("rewrite", help="Rewrite and safety-check a conveyor belt query")
    rw.add_argument("--query", required=True, help="Raw conveyor belt query string")
    rw.add_argument("--zone", default="underground_gassy", help="Target mine domain zone")
    rw.add_argument("--beam-width", type=int, default=4, help="Beam search width")
    rw.add_argument("--resistance-ohm", type=float, default=None, help="Surface resistance in Ohm")
    rw.add_argument("--eval-utc", default=None, help="Evaluation UTC ISO-8601 timestamp")

    lex = sub.add_parser("lexicon", help="Manage cover-compound lexicon editions")
    lex_sub = lex.add_subparsers(dest="lex_action", required=True)
    lex_sub.add_parser("state", help="Inspect active lexicon edition and cache states")

    lex_pub = lex_sub.add_parser("publish", help="Publish a new lexicon edition JSON file")
    lex_pub.add_argument("--expected-version", type=int, required=True)
    lex_pub.add_argument("--payload-file", required=True)
    lex_pub.add_argument("--author", default="cli-operator")
    lex_pub.add_argument("--note", default="")
    lex_pub.add_argument("--tag", default=None)

    lex_rb = lex_sub.add_parser("rollback", help="Roll back active lexicon to target version and print the rollback order")
    lex_rb.add_argument("--expected-version", type=int, required=True)
    lex_rb.add_argument("--target-version", type=int, required=True)
    lex_rb.add_argument("--author", default="cli-operator")
    lex_rb.add_argument("--note", default="")
    lex_rb.add_argument("--assessment-utc", default=None, help="Optional assessment UTC ISO-8601 timestamp for the rollback ticket")

    lex_tickets = lex_sub.add_parser("tickets", help="List persisted rollback orders (回滚单)")
    lex_tickets.add_argument("--limit", type=int, default=20)

    lex_sub.add_parser("holds", help="List active targeted recommendation holds after rollbacks")

    prb = sub.add_parser("probe", help="Run offline retrieval probe metrics (MRR, NDCG@k, Recall@k)")
    prb.add_argument("--cases-file", default=None, help="Optional JSON cases file path")
    prb.add_argument("--k", type=int, default=5, help="Cutoff k for NDCG@k and Recall@k")

    return parser


def run_cli(argv: Sequence[str] | None = None) -> tuple[int, dict[str, Any]]:
    """Execute CLI command and return (exit_code, payload_dict)."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    engine = ConveyorBeltEngine(db_path=args.db, config_dir=args.config_dir)
    try:
        if args.command == "demo":
            return 0, engine.run_demo()
        if args.command == "degraded":
            return 0, engine.run_degraded_scenarios()
        if args.command == "rewrite":
            result = engine.rewrite_query(
                raw_query=args.query,
                mine_zone=args.zone,
                beam_width=args.beam_width,
                surface_resistance_ohm=args.resistance_ohm,
                eval_utc=args.eval_utc,
            )
            return 0, result
        if args.command == "lexicon":
            if args.lex_action == "state":
                return 0, engine.get_lexicon_state()
            if args.lex_action == "tickets":
                return 0, {"rollback_tickets": engine.list_rollback_tickets(limit=args.limit)}
            if args.lex_action == "holds":
                return 0, {"active_recommendation_holds": engine.list_active_recommendation_holds()}
            if args.lex_action == "publish":
                payload = json.loads(Path(args.payload_file).read_text(encoding="utf-8"))
                return 0, engine.publish_lexicon(
                    expected_version=args.expected_version,
                    payload=payload,
                    author=args.author,
                    note=args.note,
                    edition_tag=args.tag,
                )
            if args.lex_action == "rollback":
                return 0, engine.rollback_lexicon(
                    expected_version=args.expected_version,
                    target_version=args.target_version,
                    author=args.author,
                    note=args.note,
                    assessment_utc=args.assessment_utc,
                )
        if args.command == "probe":
            cases = None
            if args.cases_file:
                cases = json.loads(Path(args.cases_file).read_text(encoding="utf-8"))
            return 0, engine.run_probe(cases=cases, k=args.k)
        return 2, {"error": f"Unknown command: {args.command}"}
    except (StaleEditionError, EditionNotFoundError, ValueError, OSError) as exc:
        payload: dict[str, Any] = {"error": str(exc), "error_type": type(exc).__name__}
        reason_code = getattr(exc, "reason_code", None)
        if reason_code:
            payload["reason_code"] = reason_code
        return 1, payload
    finally:
        engine.close()


def main(argv: Sequence[str] | None = None) -> int:
    code, payload = run_cli(argv)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
