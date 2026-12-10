"""Command-line entrypoint for timber selection demo, benchmarks, fault replay, and HTTP server."""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from typing import Sequence

from timber_select.http_api import build_http_server
from timber_select.pipeline import TimberSelectionPipeline
from timber_select.selection_audit import SelectionAuditor


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="timber_select.cli",
        description="Ancient architecture fir/cypress timber selection micro-batch CLI",
    )
    parser.add_argument(
        "--db",
        default=os.environ.get("TIMBER_DB_PATH", ":memory:"),
        help="SQLite database path (default: :memory: or TIMBER_DB_PATH)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run sample timber micro-batch selection and display JSON")
    p_demo.add_argument("--micro-size", type=int, default=3, help="Micro-batch size for demo run")
    p_demo.add_argument("--edition", default=None, help="Optional edition tag override")

    p_bench = sub.add_parser("bench", help="Execute O(N) throughput, P95 latency, and memory benchmark")
    p_bench.add_argument("--items", type=int, default=400, help="Total synthetic timber log items")
    p_bench.add_argument("--batches", type=int, default=8, help="Number of micro-batches")

    p_fault = sub.add_parser("fault-replay", help="Replay five-way parity, extreme scale, and rollback tests")
    p_fault.add_argument("--edition", default=None, help="Optional edition tag override")

    p_serve = sub.add_parser("serve", help="Start stdlib ThreadingHTTPServer API")
    p_serve.add_argument("--host", default="0.0.0.0", help="Bind host address")
    p_serve.add_argument("--port", type=int, default=8000, help="Bind port number")
    return parser


def _cmd_demo(args: argparse.Namespace) -> dict[str, object]:
    pipe = TimberSelectionPipeline(db_path=args.db)
    try:
        if args.edition:
            pipe.switch_edition(args.edition)
        records = pipe.load_sample_records()
        result = pipe.run_selection(records, micro_size=args.micro_size, commit_token="cli-demo-run")
        ledger = pipe.ledger_snapshot()
        return {"command": "demo", "selection": result, "ledger": ledger}
    finally:
        pipe.close()


def _cmd_bench(args: argparse.Namespace) -> dict[str, object]:
    pipe = TimberSelectionPipeline(db_path=args.db)
    try:
        auditor = SelectionAuditor(pipe.active_edition)
        metric = auditor.run_benchmark(total_items=args.items, batch_count=args.batches)
        return {"command": "bench", "metric": asdict(metric)}
    finally:
        pipe.close()


def _cmd_fault_replay(args: argparse.Namespace) -> dict[str, object]:
    pipe = TimberSelectionPipeline(db_path=":memory:")
    try:
        if args.edition:
            pipe.switch_edition(args.edition)
        replay = pipe.run_fault_replay()
        return {"command": "fault-replay", "replay": replay}
    finally:
        pipe.close()


def _cmd_serve(args: argparse.Namespace) -> int:
    pipe = TimberSelectionPipeline(db_path=args.db)
    server = build_http_server(pipe, host=args.host, port=args.port)
    banner = {
        "command": "serve",
        "listening": f"http://{args.host}:{args.port}",
        "edition_tag": pipe.active_edition.edition_tag,
        "journal_mode": pipe.vault.journal_mode(),
    }
    print(json.dumps(banner, ensure_ascii=False), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        pipe.close()
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "serve":
        return _cmd_serve(args)
    dispatch_map = {
        "demo": _cmd_demo,
        "bench": _cmd_bench,
        "fault-replay": _cmd_fault_replay,
    }
    output = dispatch_map[args.command](args)
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
