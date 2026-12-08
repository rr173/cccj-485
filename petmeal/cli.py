"""Command line entry points.

  python -m petmeal.central  --db data/central.db --port 8700
  python -m petmeal.station  --db data/station_a.db --station-id st_a --port 8701
  python -m petmeal.station  --db data/station_b.db --station-id st_b --port 8702
"""

from __future__ import annotations

import argparse
import json
import sys

from .http import serve


def build_central_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="central pet-meal kitchen")
    p.add_argument("--db", required=True, help="SQLite path")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8700)
    p.add_argument("--token", default=None, help="shared write token (X-Central-Token)")
    p.add_argument("--trace-gap-policy", choices=["strict", "related"], default="strict")
    p.add_argument("--access-log", action="store_true")
    return p


def build_station_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="independent care station")
    p.add_argument("--db", required=True, help="station SQLite path")
    p.add_argument("--station-id", required=True)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8701)
    p.add_argument("--token", default=None, help="station token (X-Station-Token)")
    p.add_argument("--trace-gap-policy", choices=["strict", "related"], default="strict")
    p.add_argument("--access-log", action="store_true")
    return p


def run_central(argv=None):
    args = build_central_parser().parse_args(argv)
    from .central_app import CentralApp

    app = CentralApp(args.db, trace_gap_policy=args.trace_gap_policy)
    if args.token:
        app.set_token(args.token)
    httpd = serve(app, app.router, args.host, args.port, access_log=args.access_log)
    print(json.dumps({"kind": "central", "url": f"http://{args.host}:{args.port}",
                      "db": args.db}), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        app.close()


def run_station(argv=None):
    args = build_station_parser().parse_args(argv)
    from .station_app import StationApp

    app = StationApp(args.db, args.station_id, trace_gap_policy=args.trace_gap_policy)
    if args.token:
        app.set_token(args.token)
    httpd = serve(app, app.router, args.host, args.port, access_log=args.access_log)
    print(json.dumps({"kind": "station", "station_id": args.station_id,
                      "url": f"http://{args.host}:{args.port}", "db": args.db}), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        app.close()


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "central"
    rest = sys.argv[2:]
    if mode == "central":
        run_central(rest)
    elif mode == "station":
        run_station(rest)
    else:
        print("usage: python -m petmeal.central [run] | python -m petmeal.station", file=sys.stderr)
        raise SystemExit(2)
