"""Command line: python -m roi {validate,mock,ingest,pool,report,transactions,simulate,reevaluate,serve}"""
import argparse
import json
import os
import random
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIServer, make_server

from .api import make_app
from .engine import Packs, TransactionError, loads
from .store import FILTERS, Store

PACKS = Path(__file__).resolve().parent.parent / "packs"


class ThreadingServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


def read_records(path):
    """A JSON list, a single JSON object, or JSON Lines."""
    text = (sys.stdin.buffer.read() if path == "-" else Path(path).read_bytes()).decode("utf-8-sig")
    try:
        data = loads(text)
    except ValueError:
        data = []
        for i, line in enumerate(text.split("\n"), 1):  # splitlines() would also cut inside JSON strings
            if line.strip():
                try:
                    data.append(loads(line))
                except ValueError as exc:
                    raise ValueError(f"{path}, line {i}: {exc}; nothing was loaded") from None
    return data if isinstance(data, list) else [data]


def mock(packs_dir, count, seed=7):
    """Repeatable synthetic log: each pack's worked samples, scattered over May to July 2026."""
    rng = random.Random(seed)
    start = datetime(2026, 5, 1, tzinfo=timezone.utc)
    records = []
    for path in sorted(Path(packs_dir).glob("*/samples.json")):
        samples = [s["transaction"] for s in loads(path.read_text(encoding="utf-8-sig"))]
        weights = [6 if s.get("signals", {}).get("demo_common") else 1 for s in samples]
        for i in range(count):
            txn = dict(rng.choices(samples, weights)[0])
            txn["id"] = f"mock-{i:06d}"
            txn["timestamp"] = (start + timedelta(minutes=rng.randrange(92 * 24 * 60))).isoformat()
            txn["usage"] = {k: round(float(v) * rng.uniform(0.7, 1.4), None if v == int(v) else 3)  # tokens stay whole
                            for k, v in txn.get("usage", {}).items()}
            records.append(txn)
    return records


def main(argv=None):
    parser = argparse.ArgumentParser(prog="roi")
    parser.add_argument("--db", default=os.environ.get("ROI_DB", "roi.db"))
    parser.add_argument("--packs", default=os.environ.get("ROI_PACKS", PACKS))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("validate", help="check every pack")
    commands.add_parser("ingest", help="load transactions (JSON or JSONL)").add_argument("file")
    commands.add_parser("pool", help="load shared team/system bills to allocate").add_argument("file")
    commands.add_parser("reevaluate", help="re-price an industry's history").add_argument("industry")
    p = commands.add_parser("mock", help="write a synthetic transaction log (JSONL)")
    p.add_argument("file")
    p.add_argument("--count", type=int, default=150, help="transactions per industry")
    for name, text in (("report", "ROI totals by any grouping"), ("transactions", "ROI of each transaction"),
                       ("simulate", "re-price history under one version, without saving")):
        p = commands.add_parser(name, help=text)
        if name == "transactions":
            p.add_argument("--limit", type=int, default=20)
            p.add_argument("--worst", action="store_true", help="lowest net first")
        else:
            p.add_argument("--by", default="", help="comma list, e.g. journey,channel,team,week")
        for option in (*FILTERS, "from", "to"):
            p.add_argument(f"--{option.replace('_', '-')}", dest=option, required=name == "simulate" and option == "industry")
        if name == "simulate":
            p.add_argument("--version", required=True)
    p = commands.add_parser("serve", help="dashboard and HTTP API")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    args = parser.parse_args(argv)

    try:
        packs = Packs(args.packs)
        if args.command == "validate":
            out = {i: [p["version"] for p in ps] for i, ps in packs.by_industry.items()}
        elif args.command == "mock":
            records = mock(args.packs, args.count)
            Path(args.file).write_text("".join(json.dumps(r, default=float) + "\n" for r in records), encoding="utf-8")
            out = {"written": len(records)}
        elif args.command == "serve":
            token = os.environ.get("ROI_API_TOKEN")
            if not token and args.host not in ("127.0.0.1", "localhost", "::1"):
                sys.exit("Set ROI_API_TOKEN before listening on a non-local address")
            print(f"Serving http://{args.host}:{args.port}", flush=True)
            make_server(args.host, args.port, make_app(args.db, packs, token), ThreadingServer).serve_forever()
        else:
            with Store(args.db, packs) as store:
                if args.command == "ingest":
                    out = store.ingest(read_records(args.file))
                elif args.command == "pool":
                    records = read_records(args.file)
                    for record in records:
                        store.add_pool(record)
                    out = {"accepted": len(records)}
                elif args.command == "reevaluate":
                    out = {"reevaluated": store.reevaluate(args.industry)}
                else:
                    by = [b for b in getattr(args, "by", "").split(",") if b]
                    filters = {k: getattr(args, k) for k in (*FILTERS, "from", "to")}
                    if args.command == "simulate":
                        out = store.simulate(args.industry, args.version, by, filters)
                    elif args.command == "transactions":
                        out = {"transactions": store.transactions(filters, args.limit, 0, args.worst)}
                    else:
                        out = {"rows": store.report(by, filters), "unallocated": store.unallocated(args.industry)}
        print(json.dumps(out, indent=2))
        return 1 if isinstance(out, dict) and out.get("rejected") else 0
    except KeyboardInterrupt:
        return 0
    except (ValueError, OSError, RecursionError, OverflowError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
