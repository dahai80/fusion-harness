"""Shared harness JSON-RPC 2.0 service over Unix Domain Socket (issue #394).

fusion-console v1.6 integration: one harness process serves all local
consumers (console, cowork, agent-studio) through a single well-known
socket instead of per-consumer sidecars.

Contract (newline-delimited JSON-RPC 2.0 over UDS):
- Socket path: FUSION_HARNESS_SOCKET env, default $FUSION_HOME/run/harness.sock
  (FUSION_HOME defaulting to ~/.fusion).
- Methods: hello, usage.query, gates.query, tool_admit, approval.resolve.
- Errors: {"jsonrpc":"2.0","id":...,"error":{"code":"...","message":"..."}}
  with STRING codes as the console client decodes them.
- Wire shapes (console decodes these keys exactly):
  usage.query rows carry ts + session_id; tool_admit returns allowed,
  reason, blocked_by, needs_approval, approval_id and accepts tool, args,
  user, session_id params (legacy tool_name/tool_input/agent_id/trace_id
  aliases still accepted).

Pure stdlib (socket/threading/json).
"""

import json
import logging
import os
import socket
import threading
from typing import Any, Dict, List, Optional

from fusion_harness.cas_gate import GateAuthority, GateAuthorityError, emit_stop_evidence
from fusion_harness.tool_admit import (
    VERDICT_ALLOW,
    VERDICT_DENY,
    VERDICT_PENDING,
    ToolAdmitError,
    ToolAdmitFence,
)
from fusion_harness.usage_query import UsageLedger

logger = logging.getLogger(__name__)

PROTOCOL_NAME = "fusion-harness"
PROTOCOL_VERSION = "1.6"
SOCKET_BACKLOG = 16

ERR_PARSE = "parse_error"
ERR_INVALID_REQUEST = "invalid_request"
ERR_METHOD_NOT_FOUND = "method_not_found"
ERR_INVALID_PARAMS = "invalid_params"
ERR_INTERNAL = "internal_error"


def default_socket_path() -> str:
    override = os.environ.get("FUSION_HARNESS_SOCKET", "")
    if override:
        return override
    fusion_home = os.environ.get("FUSION_HOME", os.path.expanduser("~/.fusion"))
    return os.path.join(fusion_home, "run", "harness.sock")


class HarnessService:
    """Thread-per-connection UDS JSON-RPC 2.0 server exposing usage.query,
    gates.query and tool_admit with the console v1.6 wire contract."""

    def __init__(
        self,
        socket_path: str = "",
        ledger: Optional[UsageLedger] = None,
        fence: Optional[ToolAdmitFence] = None,
        gates_provider: Any = None,
        gate_authority: Any = None,
        lifecycle_bus: Any = None,
    ) -> None:
        self.socket_path = socket_path or default_socket_path()
        self.ledger = ledger if ledger is not None else UsageLedger()
        self.fence = fence if fence is not None else ToolAdmitFence()
        # gates_provider: optional callable() -> list of gate status dicts.
        # Console's gates.query renders these; harness-side gates (human /
        # destructive) register through this hook.
        self.gates_provider = gates_provider
        # Issue #479: the #474 CAS gate authority + stop-evidence recorder
        # are exposed over RPC for Go consumers. The authority is created
        # lazily so gates.* work out of the box; the lifecycle bus is the
        # journal sink for stop_evidence.report (None = validate + log only).
        self.gate_authority = gate_authority if gate_authority is not None else GateAuthority()
        self.lifecycle_bus = lifecycle_bus
        self._sock: Optional[socket.socket] = None
        self._threads: List[threading.Thread] = []
        self._running = False

    def start(self) -> None:
        parent = os.path.dirname(self.socket_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        if os.path.exists(self.socket_path):
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            probe.settimeout(0.5)
            try:
                probe.connect(self.socket_path)
                probe.close()
                raise RuntimeError("harness socket already in use: %s" % self.socket_path)
            except (ConnectionRefusedError, FileNotFoundError):
                pass
            except socket.timeout:
                raise RuntimeError(
                    "harness socket unresponsive (probe timeout): %s" % self.socket_path
                )
            finally:
                try:
                    probe.close()
                except OSError:
                    pass
            try:
                os.unlink(self.socket_path)
            except FileNotFoundError:
                # Issue #462: the socket vanished between the exists() check
                # and the takeover — bind() below recreates it; never crash.
                pass
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(self.socket_path)
        self._sock.listen(SOCKET_BACKLOG)
        self._sock.settimeout(0.5)
        self._running = True
        accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        accept_thread.start()
        self._threads.append(accept_thread)
        logger.info("harness service listening on %s", self.socket_path)

    def stop(self) -> None:
        self._running = False
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        if os.path.exists(self.socket_path):
            try:
                os.unlink(self.socket_path)
            except OSError:
                pass
        logger.info("harness service stopped")

    def _accept_loop(self) -> None:
        while self._running:
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            thread = threading.Thread(target=self._handle, args=(conn,), daemon=True)
            thread.start()
            self._threads.append(thread)

    def _handle(self, conn: socket.socket) -> None:
        conn.settimeout(30.0)
        data = b""
        try:
            while self._running:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
                while b"\n" in data:
                    line, data = data.split(b"\n", 1)
                    if not line.strip():
                        continue
                    response = self.dispatch_line(line)
                    if response is not None:
                        conn.sendall(
                            json.dumps(response, separators=(",", ":")).encode("utf-8") + b"\n"
                        )
        except (OSError, socket.timeout):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    @staticmethod
    def _error(msg_id: Any, code: str, message: str) -> Dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": code, "message": message},
        }

    @staticmethod
    def _result(msg_id: Any, result: Dict[str, Any]) -> Dict[str, Any]:
        # Wire contract: JSON-RPC envelope for the console decoder PLUS the
        # legacy top-level fields (ok, event_id, protocol, ...) that the
        # fusion-gateway rpcResponse decoder reads. Both consumers accept
        # this superset shape.
        resp: Dict[str, Any] = {"jsonrpc": "2.0", "id": msg_id, "ok": True}
        resp.update(result)
        resp["result"] = result
        return resp

    def dispatch_line(self, line: bytes) -> Optional[Dict[str, Any]]:
        try:
            msg = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            logger.warning("service malformed line: %s", exc)
            return self._error(None, ERR_PARSE, "malformed JSON: %s" % exc)
        if not isinstance(msg, dict):
            return self._error(None, ERR_INVALID_REQUEST, "request must be an object")
        msg_id = msg.get("id")
        method = msg.get("method", "")
        params = msg.get("params", {}) or {}
        if not isinstance(params, dict):
            return self._error(msg_id, ERR_INVALID_PARAMS, "params must be an object")
        try:
            if method == "hello":
                return self._result(
                    msg_id,
                    {
                        "ok": True,
                        "protocol": PROTOCOL_NAME,
                        "version": PROTOCOL_VERSION,
                        "capabilities": [
                            "usage.query",
                            "gates.query",
                            "gates.create",
                            "gates.decide",
                            "stop_evidence.report",
                            "tool_admit",
                            "approval.resolve",
                            "post_llm",
                        ],
                    },
                )
            if method == "usage.query":
                return self._result(msg_id, self.usage_query(params))
            if method == "gates.query":
                if params.get("gate_id"):
                    return self._result(msg_id, self.gate_authority.query(params["gate_id"]))
                return self._result(msg_id, self.gates_query(params))
            if method == "gates.create":
                return self._result(msg_id, self.gates_create(params))
            if method == "gates.decide":
                return self._result(msg_id, self.gates_decide(params))
            if method == "stop_evidence.report":
                return self._result(msg_id, self.stop_evidence_report(params))
            if method == "tool_admit":
                return self._result(msg_id, self.tool_admit(params))
            if method == "approval.resolve":
                return self._result(msg_id, self.approval_resolve(params))
            if method == "pre_llm":
                return self._result(msg_id, self._pre_llm(params))
            if method == "post_llm":
                return self._result(msg_id, self._post_llm(params))
            return self._error(msg_id, ERR_METHOD_NOT_FOUND, "unknown method %r" % method)
        except GateAuthorityError as exc:
            # Issue #479: string code for the CAS gate surface — console
            # decodes string codes, a double-decide loser must read why.
            return self._error(msg_id, "gate_error", str(exc))
        except (ToolAdmitError, ValueError) as exc:
            return self._error(msg_id, ERR_INVALID_PARAMS, str(exc))
        except Exception as exc:  # noqa: BLE001 — RPC boundary must not kill conn
            logger.exception("service internal error method=%s", method)
            return self._error(msg_id, ERR_INTERNAL, str(exc))

    # -- method handlers ---------------------------------------------------

    def gates_create(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """gates.create (#474 contract): open a human-approval gate."""
        return self.gate_authority.create(
            gate_type=str(params.get("gate_type", "")),
            ref=str(params.get("ref", "")),
            payload=params.get("payload") or {},
            deadline=params.get("deadline"),
            session_id=str(params.get("session_id", "")),
        )

    def gates_decide(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """gates.decide (#474 contract): compare-and-swap decide."""
        return self.gate_authority.decide(
            gate_id=str(params.get("gate_id", "")),
            decision=str(params.get("decision", "")),
            actor=str(params.get("actor", "")),
            cas_token=str(params.get("cas_token", "")),
            session_id=str(params.get("session_id", "")),
        )

    def stop_evidence_report(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """stop_evidence.report (#477/#474 contract): emitters report, the
        harness records. Natural completion emits nothing (emitted=False)."""
        ev = emit_stop_evidence(
            self.lifecycle_bus,
            reason=str(params.get("reason", "")),
            requested_at=params.get("requested_at"),
            receipt=str(params.get("receipt", "")),
            terminal=str(params.get("terminal", "")),
            final_cost=params.get("final_cost"),
            session_id=str(params.get("session_id", "")),
        )
        return {"ok": True, "emitted": ev is not None}

    def usage_query(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """usage.query with console wire keys: rows carry ts + session_id
        (legacy timestamp key kept for backward compatibility)."""
        out = self.ledger.query(
            session_id=str(params.get("session_id", "")),
            trace_id=str(params.get("trace_id", "")),
            user=str(params.get("user", "")),
            since=float(params.get("since", 0.0) or 0.0),
            until=float(params.get("until", 0.0) or 0.0),
            granularity=str(params.get("granularity", "") or ""),
            tenant_id=str(params.get("tenant_id", "")),
        )
        rows = []
        for row in out["rows"]:
            ts = row.get("timestamp", 0.0)
            rows.append(
                {
                    **row,
                    "ts": ts,
                    "session_id": row.get("session_id", ""),
                }
            )
        return {"rows": rows, "total": out["total"]}

    def gates_query(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """gates.query: pending human-approval gates + any provider gates.
        The fence's pending L2 approvals are always exposed; the optional
        gates_provider contributes additional gate records."""
        gates: List[Dict[str, Any]] = []
        for req in self.fence._approvals.values():
            current = self.fence.get_approval(req.approval_id)
            gates.append(
                {
                    "gate_id": req.approval_id,
                    "kind": "tool_approval",
                    "tool": req.tool_name,
                    "status": current.status if current is not None else req.status,
                    "session_id": req.session_id,
                    "user": req.agent_id,
                    "created_at": req.created_at,
                }
            )
        if self.gates_provider is not None:
            try:
                extra = self.gates_provider()
                if extra:
                    gates.extend(extra)
            except Exception as exc:  # noqa: BLE001 — provider isolation
                logger.warning("gates_provider failed: %s", exc)
        session_id = str(params.get("session_id", ""))
        if session_id:
            gates = [g for g in gates if g.get("session_id") == session_id]
        return {"gates": gates}

    def tool_admit(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """tool_admit with the console wire contract: params tool, args,
        user, session_id (legacy aliases tool_name, tool_input, agent_id,
        trace_id accepted). Result keys: allowed, reason, blocked_by,
        needs_approval, approval_id (+ legacy verdict)."""
        tool_name = str(params.get("tool") or params.get("tool_name") or "")
        tool_input = params.get("args")
        if tool_input is None:
            tool_input = params.get("tool_input")
        if not isinstance(tool_input, dict):
            tool_input = {}
        user = str(params.get("user") or params.get("agent_id") or "")
        session_id = str(params.get("session_id", ""))
        trace_id = str(params.get("trace_id", ""))
        verdict = self.fence.tool_admit(
            tool_name=tool_name,
            tool_input=tool_input,
            agent_id=user,
            session_id=session_id,
            trace_id=trace_id,
        )
        blocked_by = ""
        if verdict.verdict == VERDICT_DENY:
            blocked_by = "deny_list" if "deny pattern" in verdict.reason else "policy"
        elif verdict.verdict == VERDICT_PENDING:
            blocked_by = "approval"
        return {
            "allowed": verdict.verdict == VERDICT_ALLOW,
            "verdict": verdict.verdict,
            "reason": verdict.reason,
            "blocked_by": blocked_by,
            "needs_approval": verdict.verdict == VERDICT_PENDING,
            "approval_id": verdict.pending_approval_id,
        }

    def approval_resolve(self, params: Dict[str, Any]) -> Dict[str, Any]:
        req = self.fence.resolve_approval(
            approval_id=str(params.get("approval_id", "")),
            approve=bool(params.get("approve", False)),
            expected_version=int(params.get("expected_version", 0)),
            decided_by=str(params.get("decided_by", "console-ui")),
        )
        return {
            "approval_id": req.approval_id,
            "status": req.status,
            "version": req.version,
            "decided_by": req.decided_by,
        }

    def _pre_llm(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """pre_llm: gateway budget probe before an LLM call. With no budget
        policy wired the shared daemon answers pass — admission stays with
        the gateway (issue #416)."""
        budget = int(params.get("budget_tokens", 0) or 0)
        raw = int(params.get("raw_tokens", 0) or 0)
        verdict = "deny" if budget > 0 and raw > budget else "pass"
        logger.info("pre_llm budget=%d raw=%d verdict=%s", budget, raw, verdict)
        return {"ok": True, "verdict": verdict}

    def _post_llm(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """post_llm: gateway forwards a completed LLM call for ledger recording.
        Idempotent by request_id (INSERT OR IGNORE)."""
        event_id = str(params.get("request_id", "") or params.get("event_id", "") or "")
        if not event_id:
            raise ValueError("missing request_id/event_id")
        inserted = self.ledger.record_post_llm(params)
        logger.info("post_llm event=%s deduped=%s", event_id, not inserted)
        return {"ok": True, "event_id": event_id, "deduped": not inserted}


def start_unix_server(
    socket_path: str = "",
    ledger: Optional[UsageLedger] = None,
    fence: Optional[ToolAdmitFence] = None,
    gates_provider: Any = None,
    gate_authority: Any = None,
    lifecycle_bus: Any = None,
) -> HarnessService:
    """Start the shared harness UDS service and return the running server.

    Socket path resolution: explicit arg > FUSION_HARNESS_SOCKET >
    $FUSION_HOME/run/harness.sock."""
    server = HarnessService(
        socket_path=socket_path,
        ledger=ledger,
        fence=fence,
        gates_provider=gates_provider,
        gate_authority=gate_authority,
        lifecycle_bus=lifecycle_bus,
    )
    server.start()
    return server


__all__ = [
    "HarnessService",
    "PROTOCOL_NAME",
    "PROTOCOL_VERSION",
    "default_socket_path",
    "start_unix_server",
]
