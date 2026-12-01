"""Ký và kiểm request HMAC giữa eapp-hub và App_Control.

Bản gốc: Self-hosted-infrastructure/Shared-Control/App_Control/signing.py. eapp-hub dùng đúng file này
(sync-control.py chép sang cả app lẫn hub). Không import Django để hub và app dùng chung.

Chuỗi được ký (mỗi phần một dòng):
    METHOD
    đường dẫn đầy đủ kèm query (request.get_full_path())
    timestamp (giây, UTC)
    nonce (hex ngẫu nhiên)
    sha256 hex của body
"""
import hashlib
import hmac
import secrets
import time

HEADER_TIMESTAMP = "X-Control-Timestamp"
HEADER_NONCE = "X-Control-Nonce"
HEADER_SIGNATURE = "X-Control-Signature"
HEADER_ACTOR = "X-Hub-Actor"
MAX_SKEW_SECONDS = 60


def canonical(method, path, timestamp, nonce, body=b""):
    return "\n".join(
        [method.upper(), path, str(timestamp), nonce, hashlib.sha256(body or b"").hexdigest()]
    ).encode("utf-8")


def _digest(secret, message):
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def sign(secret, method, path, body=b"", timestamp=None, nonce=None):
    """Trả về dict header để gửi kèm request."""
    if not secret:
        raise ValueError("empty secret")
    timestamp = int(time.time() if timestamp is None else timestamp)
    nonce = nonce or secrets.token_hex(16)
    return {
        HEADER_TIMESTAMP: str(timestamp),
        HEADER_NONCE: nonce,
        HEADER_SIGNATURE: _digest(secret, canonical(method, path, timestamp, nonce, body)),
    }


def verify(secrets_list, method, path, body, timestamp, nonce, signature, now=None):
    """Trả None nếu hợp lệ, ngược lại trả mã lỗi ngắn.

    secrets_list: danh sách khoá đang nhận (cho phép đổi khoá: khoá mới + khoá cũ trong lúc chuyển).
    """
    if not (timestamp and nonce and signature):
        return "missing_headers"
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        return "bad_timestamp"
    now = time.time() if now is None else now
    if abs(now - ts) > MAX_SKEW_SECONDS:
        return "stale_timestamp"
    if len(nonce) < 16 or len(nonce) > 64:
        return "bad_nonce"
    message = canonical(method, path, ts, nonce, body)
    for secret in secrets_list:
        if secret and hmac.compare_digest(_digest(secret, message), signature):
            return None
    return "bad_signature"
