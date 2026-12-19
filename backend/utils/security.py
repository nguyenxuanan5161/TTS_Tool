import base64
import json
import os
import re
import time
import unicodedata
from pathlib import Path
from typing import Any, Dict, Optional, Tuple


# Patterns for secret redaction in logs / console / HTTP inspector
_BEARER_RE = re.compile(r"(Bearer\s+)([A-Za-z0-9\-_]+\.[A-Za-z0-9\-_]+\.[A-Za-z0-9\-_]+|[A-Za-z0-9\-_\.=]{12,})", re.IGNORECASE)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9\-_]{10,}\.[A-Za-z0-9\-_]{10,}\.[A-Za-z0-9\-_]{10,}\b")
_COOKIE_TOKEN_RE = re.compile(r"(aivoice_refresh_token\s*=\s*)([^;\s\"']+)", re.IGNORECASE)
_JSON_SECRET_RE = re.compile(
    r'("(?:access_token|refresh_token|authorization|cookie|aivoice_refresh_token|token)"\s*:\s*")([^"]+)(")',
    re.IGNORECASE,
)

SENSITIVE_HEADER_KEYS = {
    "authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "proxy-authorization",
}
SENSITIVE_BODY_KEYS = {
    "access_token",
    "refresh_token",
    "aivoice_refresh_token",
    "token",
    "password",
    "secret",
}


def mask_token(token: Optional[str], visible_prefix: int = 8, visible_suffix: int = 4) -> str:
    """Return a masked representation of a token for UI/log display."""
    if not token:
        return ""
    raw = str(token).strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    if len(raw) <= visible_prefix + visible_suffix + 4:
        return "***"
    return f"{raw[:visible_prefix]}...{raw[-visible_suffix:]}"


def redact_text(text: str) -> str:
    """Mask sensitive tokens, JWTs, Authorization headers, and cookies in arbitrary strings."""
    if not text:
        return text
    result = _BEARER_RE.sub(lambda m: f"{m.group(1)}{mask_token(m.group(2))}", text)
    result = _COOKIE_TOKEN_RE.sub(lambda m: f"{m.group(1)}{mask_token(m.group(2))}", result)
    result = _JSON_SECRET_RE.sub(lambda m: f"{m.group(1)}{mask_token(m.group(2))}{m.group(3)}", result)
    result = _JWT_RE.sub(lambda m: mask_token(m.group(0)), result)
    return result


def redact_dict(data: Any) -> Any:
    """Recursively mask sensitive keys and string values in dicts/lists."""
    if isinstance(data, dict):
        sanitized = {}
        for k, v in data.items():
            kl = str(k).lower()
            if kl in SENSITIVE_HEADER_KEYS or kl in SENSITIVE_BODY_KEYS:
                if isinstance(v, str):
                    if kl == "authorization" and v.lower().startswith("bearer "):
                        sanitized[k] = f"Bearer {mask_token(v)}"
                    elif kl in ("cookie", "set-cookie"):
                        sanitized[k] = redact_text(v)
                    else:
                        sanitized[k] = mask_token(v)
                else:
                    sanitized[k] = "***"
            else:
                sanitized[k] = redact_dict(v)
        return sanitized
    if isinstance(data, list):
        return [redact_dict(item) for item in data]
    if isinstance(data, str):
        return redact_text(data)
    return data


def normalize_raw_token(token: str) -> str:
    """Strip optional 'Bearer ' or 'aivoice_refresh_token=' prefix and whitespace."""
    if not token:
        return ""
    t = str(token).strip()
    if t.lower().startswith("bearer "):
        t = t[7:].strip()
    if t.lower().startswith("aivoice_refresh_token="):
        t = t.split("=", 1)[1].split(";", 1)[0].strip()
    return t


def decode_jwt_payload(token: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """
    Decode JWT payload locally (without verifying signature) to inspect exp, iat, email, etc.
    Returns (payload_dict, error_message).
    """
    if not token:
        return None, "Chưa có token"
    raw = normalize_raw_token(token)
    parts = raw.split(".")
    if len(parts) != 3:
        return None, "Định dạng không phải JWT (thiếu 3 phần)"
    try:
        payload_b64 = parts[1]
        padding = "=" * (-len(payload_b64) % 4)
        decoded_bytes = base64.urlsafe_b64decode(payload_b64 + padding)
        payload = json.loads(decoded_bytes.decode("utf-8"))
        if not isinstance(payload, dict):
            return None, "Payload JWT không hợp lệ"
        return payload, None
    except Exception as exc:
        return None, f"Không thể giải mã JWT: {exc}"


def get_jwt_expiry_info(token: Optional[str], now_ts: Optional[float] = None) -> Dict[str, Any]:
    """Return structured expiry metadata for a JWT token."""
    now = now_ts if now_ts is not None else time.time()
    if not token:
        return {
            "present": False,
            "is_jwt": False,
            "masked": "",
            "exp": None,
            "iat": None,
            "remaining_seconds": None,
            "expired": True,
            "status": "missing",
            "claims": {},
        }
    payload, err = decode_jwt_payload(token)
    if err or not payload:
        return {
            "present": True,
            "is_jwt": False,
            "masked": mask_token(token),
            "exp": None,
            "iat": None,
            "remaining_seconds": None,
            "expired": False,
            "status": "opaque",
            "error": err,
            "claims": {},
        }
    exp = payload.get("exp")
    iat = payload.get("iat")
    remaining = None
    expired = False
    status = "valid"
    if isinstance(exp, (int, float)):
        remaining = int(exp - now)
        if remaining <= 0:
            expired = True
            status = "expired"
        elif remaining <= 3600:
            status = "expiring_soon"
    safe_claims = {
        "sub": payload.get("sub"),
        "email": payload.get("email"),
        "username": payload.get("preferred_username") or payload.get("username"),
        "name": payload.get("name"),
        "azp": payload.get("azp"),
    }
    return {
        "present": True,
        "is_jwt": True,
        "masked": mask_token(token),
        "exp": exp,
        "iat": iat,
        "remaining_seconds": remaining,
        "expired": expired,
        "status": status,
        "claims": {k: v for k, v in safe_claims.items() if v is not None},
    }


def safe_resolve_under(base_dir: Path, relative_or_name: str) -> Path:
    """
    Resolve a user-supplied filename/path safely under base_dir.
    Raises ValueError on Path Traversal attempts.
    """
    if not relative_or_name or "\x00" in relative_or_name:
        raise ValueError("Tên file không hợp lệ")
    base_resolved = base_dir.resolve()
    candidate = (base_resolved / relative_or_name).resolve()
    try:
        candidate.relative_to(base_resolved)
    except ValueError:
        raise ValueError("Đường dẫn vượt ngoài thư mục cho phép (Path Traversal bị chặn)")
    return candidate


def slugify_vietnamese(text: str, max_length: int = 48) -> str:
    """Convert Vietnamese text into a clean ASCII filename slug."""
    if not text:
        return "audio"
    text = text.replace("đ", "d").replace("Đ", "D")
    normalized = unicodedata.normalize("NFKD", text)
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii")
    ascii_text = ascii_text.lower()
    ascii_text = re.sub(r"[^a-z0-9]+", "_", ascii_text).strip("_")
    if not ascii_text:
        return "audio"
    return ascii_text[:max_length].rstrip("_") or "audio"


def atomic_write_json(path: Path, data: Any) -> None:
    """Write JSON atomically using a temporary file and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)
