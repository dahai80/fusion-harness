"""Quickstart agent (issue #287): a first-10-minutes fusion-harness demo.

One file, stdlib + the openai client only — no agent framework. It talks
to fusion-gateway (http://localhost:11432) so the demo exercises the
gateway's hybrid local/cloud routing instead of hardcoding one backend:

  1. Summarize a local file   -> routed LOCAL  (small, sensitive).
  2. Generate a long document -> routed CLOUD  (long output crosses the
     gateway's token threshold).

The single tool (read a local file) is permission-checked through the
harness permission engine — deny-first: anything not explicitly allowed
is refused.

Offline variant (data sovereignty): point the gateway at
routing.mode=local and drop the network — task 1 still passes; run with
`--offline` so task 2's failure is reported as the expected outcome.

Routing decision per task is printed to stdout, read from the gateway's
`route decision` log line (X-Fusion-Route response header when present).

Usage:
    pip install openai
    export FUSION_GATEWAY_API_KEY=<key from fusion-gateway config>
    python examples/quickstart_agent.py            # online hybrid demo
    python examples/quickstart_agent.py --offline  # local-only demo
"""

import argparse
import json
import os
import re
import sys
import time

from fusion_harness.permissions import PermissionEngine, PermissionRule

BASE_URL = os.environ.get("FUSION_GATEWAY_BASE_URL", "http://localhost:11432/v1")
API_KEY = os.environ.get("FUSION_GATEWAY_API_KEY", "")
MODEL = os.environ.get("FUSION_QUICKSTART_MODEL", "qwen3.5-4b-4bit")


def _gateway_log_default() -> str:
    """Newest fusion-gateway log: env override, then the runtime log dir
    (~/.fusion-gateway/logs/gateway-<date>.log), then the repo stdout log."""
    env = os.environ.get("FUSION_GATEWAY_LOG", "")
    if env:
        return env
    log_dir = os.path.expanduser("~/.fusion-gateway/logs")
    try:
        candidates = sorted(
            (p for p in os.listdir(log_dir) if p.startswith("gateway-") and p.endswith(".log")),
            reverse=True,
        )
        if candidates:
            return os.path.join(log_dir, candidates[0])
    except OSError:
        pass
    return os.path.expanduser("~/fusion/fusion-gateway/gateway.stdout.log")


GATEWAY_LOG = _gateway_log_default()
DEMO_DATA = os.path.join(os.path.dirname(__file__), "demo_data")
DEMO_FILE = os.path.join(DEMO_DATA, "quickstart_notes.txt")

_log = lambda *a: print(*a, flush=True)  # noqa: E731


def ensure_demo_file() -> str:
    """Create the demo file the agent will read (idempotent)."""
    demo_file = os.path.join(DEMO_DATA, "quickstart_notes.txt")
    os.makedirs(DEMO_DATA, exist_ok=True)
    if not os.path.exists(demo_file):
        with open(demo_file, "w") as fh:
            fh.write(
                "Fusion quickstart demo notes\n"
                "============================\n"
                "The fusion stack runs entirely on this Apple Silicon machine.\n"
                "fusion-mlx serves models on port 11434; fusion-gateway fronts it\n"
                "on port 11432 and routes each request local or cloud. Sensitive\n"
                "stays local: this file never leaves the machine in the offline\n"
                "variant of this demo.\n"
            )
    return demo_file


def make_permission_engine() -> PermissionEngine:
    """Deny-first engine: only read_file inside demo_data is allowed."""
    return PermissionEngine(
        mode="default",
        rules=[
            PermissionRule(
                action="allow",
                tool="read_file",
                path_scope=[DEMO_DATA],
                description="quickstart demo: read demo notes only",
            )
        ],
    )


PERMISSIONS = None


def tool_read_file(path: str) -> str:
    """The demo's single tool — permission-checked, deny-first."""
    decision = PERMISSIONS.evaluate("read_file", {"path": path})
    if decision.decision != "allow":
        return "PERMISSION DENIED (%s): %s" % (decision.decision, decision.reason)
    try:
        with open(path) as fh:
            return fh.read()
    except OSError as exc:
        return "READ ERROR: %s" % exc


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a local file's text content.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    }
]


def log_byte_offset() -> int:
    try:
        return os.path.getsize(GATEWAY_LOG)
    except OSError:
        return -1


def read_route_decision(offset: int, header_value: str = "") -> str:
    """Routing decision for one task: X-Fusion-Route response header when
    the gateway sets it, else the newest 'route decision' log line written
    after the request started (JSON slog: backend / reason fields)."""
    if header_value:
        return header_value
    if offset < 0:
        return "unknown (gateway log not found: %s)" % GATEWAY_LOG
    try:
        with open(GATEWAY_LOG, "rb") as fh:
            fh.seek(offset)
            chunk = fh.read().decode("utf-8", "replace")
    except OSError as exc:
        return "unknown (%s)" % exc
    decisions = [ln for ln in chunk.splitlines() if "route decision" in ln]
    if not decisions:
        return "unknown (no route decision logged)"
    line = decisions[-1]
    try:
        rec = json.loads(line)
        return "%s (%s)" % (rec.get("backend", "unknown"), rec.get("reason", ""))
    except ValueError:
        backend = re.search(r'"backend=([a-z]+)"|backend=(\w+)', line)
        reason = re.search(r'"reason=([^"]+)"|reason=(\S+)', line)
        where = backend.group(1) or backend.group(2) if backend else "unknown"
        why = (reason.group(1) or reason.group(2)) if reason else ""
        return "%s (%s)" % (where, why)


def answer_text(msg) -> str:
    """Issue #301: thinking models (Qwen3.x via fusion-mlx) can return an
    empty content with the answer in reasoning_content — fall back to it."""
    return str(getattr(msg, "content", None) or getattr(msg, "reasoning_content", "") or "")


def run_task(client, name: str, user_prompt: str, expect_success: bool = True) -> bool:
    """One agent task: minimal tool-calling loop + routing decision print."""
    _log("\n=== task: %s ===" % name)
    offset = log_byte_offset()
    messages = [
        {
            "role": "system",
            "content": "You are a local demo agent. Use the read_file tool when asked about local files.",
        },
        {"role": "user", "content": user_prompt},
    ]
    started = time.time()
    try:
        for _ in range(6):
            raw = None
            for attempt in range(5):
                try:
                    raw = client.chat.completions.with_raw_response.create(
                        model=MODEL, messages=messages, tools=TOOLS, max_tokens=4000
                    )
                    break
                except Exception as exc:  # noqa: BLE001
                    if "429" not in str(exc) or attempt == 4:
                        raise
                    time.sleep(2**attempt)
                    _log("retry %d/4 after rate limit" % (attempt + 1))
            route_header = raw.headers.get("x-fusion-route", "")
            resp = raw.parse()
            msg = resp.choices[0].message
            calls = msg.tool_calls or []
            if not calls:
                _log("route: %s" % read_route_decision(offset, route_header))
                _log("answer: %s" % answer_text(msg).strip()[:400])
                return True
            messages.append(
                {
                    "role": "assistant",
                    "content": msg.content or "",
                    "tool_calls": [
                        {
                            "id": c.id,
                            "type": "function",
                            "function": {
                                "name": c.function.name,
                                "arguments": c.function.arguments,
                            },
                        }
                        for c in calls
                    ],
                }
            )
            for c in calls:
                args = json.loads(c.function.arguments or "{}")
                result = tool_read_file(args.get("path", ""))
                _log(
                    "tool: read_file(%s) -> %s"
                    % (args.get("path", ""), result[:60].replace("\n", " "))
                )
                messages.append({"role": "tool", "tool_call_id": c.id, "content": result})
        _log("route: %s" % read_route_decision(offset))
        _log("answer: stopped at turn limit")
        return True
    except Exception as exc:  # noqa: BLE001 - demo reports any failure
        _log("route: %s" % read_route_decision(offset))
        _log("task failed: %s" % str(exc)[:200])
        if expect_success:
            return False
        _log("expected in offline mode (no network, cloud unreachable) — demo outcome OK")
        return True
    finally:
        _log("elapsed: %.1fs" % (time.time() - started))


def main() -> int:
    global PERMISSIONS
    parser = argparse.ArgumentParser(description="fusion-harness quickstart agent")
    parser.add_argument(
        "--offline", action="store_true", help="gateway runs local-only, network dropped"
    )
    args = parser.parse_args()
    PERMISSIONS = make_permission_engine()

    try:
        from openai import OpenAI
    except ImportError:
        _log("missing dependency: pip install openai")
        return 2

    demo_file = ensure_demo_file()
    if not API_KEY:
        _log("set FUSION_GATEWAY_API_KEY (gateway /v1 requires it)")
        return 2
    client = OpenAI(base_url=BASE_URL, api_key=API_KEY)

    _log("gateway: %s  model: %s  offline: %s" % (BASE_URL, MODEL, args.offline))
    ok = run_task(
        client,
        "summarize local file (expected: routed LOCAL)",
        "Read the file %s with the read_file tool and summarize it in one sentence." % demo_file,
    )
    ok = (
        run_task(
            client,
            "generate long document (expected: routed CLOUD)",
            "Write a ~1500-word essay titled 'Why local-first AI matters', "
            "with an introduction, five sections and a conclusion. Do not use tools.",
            expect_success=not args.offline,
        )
        and ok
    )

    _log("\n=== result: %s ===" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
