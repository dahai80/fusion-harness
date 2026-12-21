import json
import logging
import socket as _socket

from fusion_harness.service import HarnessService

logger = logging.getLogger(__name__)


def test_worker_failed_attempt_and_retry_keep_attribution():
    import os

    sock = "/tmp/rfc012-integ.sock"
    try:
        os.unlink(sock)
    except FileNotFoundError:
        pass
    svc = HarnessService(socket_path=sock)
    svc.start()
    try:

        def rpc(method, params, msg_id):
            c = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
            c.connect(sock)
            c.sendall(
                (
                    json.dumps({"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params})
                    + "\n"
                ).encode()
            )
            data = b""
            while b"\n" not in data:
                chunk = c.recv(65536)
                if not chunk:
                    break
                data += chunk
            c.close()
            return json.loads(data.split(b"\n")[0].decode())

        common = {
            "provider": "fusion-mlx",
            "model": "glm-5",
            "metered_tokens": 11,
            "completion_tokens": 3,
            "cached_tokens": 0,
            "raw_tokens": 11,
            "tenant_id": "team-t",
        }
        rpc(
            "post_llm",
            {
                **common,
                "request_id": "r-fail",
                "abort": True,
                "trace_context": {
                    "work_item_id": "WI-X",
                    "dispatch_id": "a1",
                    "agent_name": "worker-p",
                },
            },
            1,
        )
        rpc(
            "post_llm",
            {
                **common,
                "request_id": "r-retry",
                "trace_context": {
                    "work_item_id": "WI-X",
                    "dispatch_id": "a2",
                    "agent_name": "worker-p",
                },
            },
            2,
        )
        resp = rpc("usage.query", {"session_id": "WI-X", "tenant_id": "team-t"}, 3)
        rows = resp["result"]["rows"]
        assert len(rows) == 2
        sources = {r["source"] for r in rows}
        assert sources == {"agent:worker-p"}
        attempts = {r["trace_id"] for r in rows}
        assert attempts == {"a1", "a2"}
        # Replay must not change totals
        rpc(
            "post_llm",
            {
                **common,
                "request_id": "r-retry",
                "trace_context": {
                    "work_item_id": "WI-X",
                    "dispatch_id": "a2",
                    "agent_name": "worker-p",
                },
            },
            4,
        )
        resp2 = rpc("usage.query", {"session_id": "WI-X", "tenant_id": "team-t"}, 5)
        assert len(resp2["result"]["rows"]) == 2
        logger.info("integration test passed: worker retry attribution preserved")
    finally:
        svc.stop()
        try:
            os.unlink(sock)
        except FileNotFoundError:
            pass
