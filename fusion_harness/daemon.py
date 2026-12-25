"""Shared harness UDS daemon executable (issue #416).

One process, one socket, one durable ledger: serves the Gateway v1.0
write half (hello / pre_llm / post_llm) and the Console read half
(usage.query / gates.query / tool_admit / approval.resolve) with a
single JSON-RPC 2.0 dispatcher. Two dispatchers must never race on the
same socket path — start() refuses a live socket instead of unlinking.

Launch:
    python -m fusion_harness.daemon [--socket PATH] [--ledger PATH]

Pure stdlib.
"""

import argparse
import logging
import signal
import sys
import threading

from fusion_harness.service import default_socket_path, start_unix_server
from fusion_harness.usage_query import UsageLedger

logger = logging.getLogger("fusion_harness.daemon")


def build_server(argv=None):
    """Parse flags, wire ledger + stop-evidence journal, start the socket
    server, return it. Split from main() so tests can drive the wiring
    without signal-handler main-thread constraints."""
    parser = argparse.ArgumentParser(
        prog="fusion-harnessd",
        description="Shared harness UDS daemon: Gateway ingest + Console usage.query on one socket.",
    )
    parser.add_argument(
        "--socket",
        default="",
        help="UNIX socket path (default: $FUSION_HARNESS_SOCKET or $FUSION_HOME/run/harness.sock)",
    )
    parser.add_argument(
        "--ledger",
        default="",
        help="SQLite usage ledger path (default: in-memory unless FUSION_HARNESS_LEDGER is set)",
    )
    parser.add_argument(
        "--jsonl-dir",
        default="",
        help="LifecycleBus JSONL journal dir (default: $FUSION_HARNESS_JSONL_DIR or unset)",
    )
    parser.add_argument("--verbose", action="store_true", help="debug logging")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    import os

    ledger_path = args.ledger or os.environ.get("FUSION_HARNESS_LEDGER", "")
    if ledger_path:
        logger.info("durable ledger at %s", ledger_path)
    else:
        logger.warning("no --ledger given: usage rows are in-memory only and lost on exit")
    socket_path = args.socket or default_socket_path()
    logger.info("starting shared daemon on %s", socket_path)

    # Issue #482: wire the stop-evidence journal sink — without it every
    # real deployment gets emitted: false and the authority record is lost
    # on daemon exit. Flag > env > unset (warn, mirroring the ledger rule).
    jsonl_dir = args.jsonl_dir or os.environ.get("FUSION_HARNESS_JSONL_DIR", "")
    lifecycle_bus = None
    if jsonl_dir:
        from fusion_harness import LifecycleBus

        lifecycle_bus = LifecycleBus(jsonl_dir=jsonl_dir)
        logger.info("stop-evidence journal at %s", jsonl_dir)
    else:
        logger.warning(
            "no --jsonl-dir given: stop_evidence.report is validated but not "
            "journaled (authority record lost on exit)"
        )

    server = start_unix_server(
        socket_path=socket_path,
        ledger=UsageLedger(ledger_path),
        lifecycle_bus=lifecycle_bus,
    )
    logger.info(
        "fusion-harnessd ready: clients = gateway (hello/pre_llm/post_llm), console (usage.query/gates.query/tool_admit)"
    )
    return server


def main(argv=None) -> int:
    server = build_server(argv)
    stop = threading.Event()

    def _handle_signal(signum, frame):
        logger.info("signal %s received — stopping daemon", signum)
        stop.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    while not stop.is_set():
        stop.wait(1.0)
    server.stop()
    logger.info("daemon stopped cleanly")
    return 0


if __name__ == "__main__":
    sys.exit(main())
