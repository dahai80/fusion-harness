"""HMAC request signer for deck-run telemetry (issue #307).

Signature string: "{METHOD}\n{PATH}\n{TIMESTAMP}\n{NONCE}\n{SHA256_HEX(body)}"
over canonical JSON, HMAC-SHA256 v1. Headers: X-Fusion-Key-Id /
X-Fusion-Timestamp / X-Fusion-Nonce (128-bit) / X-Fusion-Signature /
X-Idempotency-Key (= event_id). Timestamps allow max_skew_sec=300;
verification compares in constant time. Spool flushes MUST re-sign with a
fresh timestamp/nonce — old headers are never cached.

Pure stdlib (hmac/hashlib/secrets).
"""

import hashlib
import hmac
import json
import secrets
import time
from typing import Any, Dict

SIGNATURE_VERSION = "v1"
HEADER_KEY_ID = "X-Fusion-Key-Id"
HEADER_TIMESTAMP = "X-Fusion-Timestamp"
HEADER_NONCE = "X-Fusion-Nonce"
HEADER_SIGNATURE = "X-Fusion-Signature"
HEADER_IDEMPOTENCY = "X-Idempotency-Key"

MAX_SKEW_SEC = 300


class SignatureError(Exception):
    pass


def canonical_body(payload: Any) -> bytes:
    """Canonical JSON: sorted keys, no whitespace — same bytes on both ends."""
    if isinstance(payload, bytes):
        return payload
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign_request(
    method: str,
    path: str,
    body: Any,
    key_id: str,
    secret: str,
    timestamp: int = None,
    nonce: str = None,
) -> Dict[str, str]:
    """Build the signed header set for one request. Fresh timestamp+nonce
    on every call — callers must never reuse a signed header set."""
    if not key_id or not secret:
        raise SignatureError("key_id and secret are required")
    ts = int(time.time()) if timestamp is None else int(timestamp)
    nonce = nonce or secrets.token_hex(16)
    body_bytes = canonical_body(body)
    string_to_sign = "%s\n%s\n%d\n%s\n%s" % (
        method.upper(),
        path,
        ts,
        nonce,
        hashlib.sha256(body_bytes).hexdigest(),
    )
    signature = hmac.new(
        secret.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return {
        HEADER_KEY_ID: key_id,
        HEADER_TIMESTAMP: str(ts),
        HEADER_NONCE: nonce,
        HEADER_SIGNATURE: "%s=%s" % (SIGNATURE_VERSION, signature),
        HEADER_IDEMPOTENCY: "",
    }


def verify_request(
    method: str,
    path: str,
    body: Any,
    headers: Dict[str, str],
    secret: str,
    now: int = None,
) -> bool:
    """Constant-time verification of a signed request; rejects timestamps
    outside max_skew_sec. Malformed headers raise SignatureError (loud,
    never a silent pass)."""
    try:
        ts = int(str(headers[HEADER_TIMESTAMP]))
        sig_header = headers[HEADER_SIGNATURE]
        nonce = headers[HEADER_NONCE]
    except (KeyError, ValueError) as exc:
        raise SignatureError("malformed signature headers: %s" % exc)
    version, _, signature = sig_header.partition("=")
    if version != SIGNATURE_VERSION or not signature or not nonce:
        raise SignatureError("malformed signature header format")
    now = int(time.time()) if now is None else int(now)
    if abs(now - ts) > MAX_SKEW_SEC:
        return False
    body_bytes = canonical_body(body)
    string_to_sign = "%s\n%s\n%d\n%s\n%s" % (
        method.upper(),
        path,
        ts,
        nonce,
        hashlib.sha256(body_bytes).hexdigest(),
    )
    expected = hmac.new(
        secret.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature)
