import csv
import io
import re
from datetime import datetime, timezone
from typing import Any, Dict, List

from backend.utils.security import get_jwt_expiry_info, normalize_raw_token

_HEADER_WORDS = {"email", "e-mail", "username", "account", "tai_khoan", "tài khoản"}


def clean_token(token: str) -> str:
    t = normalize_raw_token(token)
    if t.lower().startswith("aivoice_refresh_token="):
        t = t.split("=", 1)[1].split(";", 1)[0].strip()
    return t


def parse_accounts_text(raw_text: str) -> List[Dict[str, str]]:
    """
    Parse email + password pairs from pasted text or CSV/TXT content.
    Supported delimiters per line: '|', ':', ',', ';', or TAB.
    Optional 3rd column is treated as display label/name.
    Deduplicates by lowercase email and skips empty lines / comments / CSV headers.
    """
    if not raw_text or not raw_text.strip():
        return []

    seen = set()
    accounts: List[Dict[str, str]] = []

    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        parts: List[str] = []
        if "|" in line:
            parts = [p.strip() for p in line.split("|")]
        elif "\t" in line:
            parts = [p.strip() for p in line.split("\t")]
        elif ";" in line:
            parts = [p.strip() for p in line.split(";")]
        elif "," in line:
            try:
                parts = [p.strip() for p in next(csv.reader(io.StringIO(line)))]
            except Exception:
                parts = [p.strip() for p in line.split(",")]
        elif ":" in line:
            parts = [p.strip() for p in line.split(":", 2)]
        else:
            # Whitespace fallback: email password [name]
            parts = re.split(r"\s+", line, maxsplit=2)

        if len(parts) < 2:
            continue

        email = parts[0].strip()
        password = parts[1].strip()
        name = parts[2].strip() if len(parts) >= 3 else ""

        if not email or not password:
            continue
        if email.lower() in _HEADER_WORDS:
            continue

        key = email.lower()
        if key in seen:
            continue
        seen.add(key)

        suggested_name = name or (email.split("@")[0] if "@" in email else email)
        accounts.append(
            {
                "email": email,
                "password": password,
                "name": suggested_name,
            }
        )
    return accounts


def build_single_export_item(record: Dict[str, Any]) -> Dict[str, Any]:
    """
    Build a clean, password-free single-account exchange object compatible with
    ahntts.io.vn's single quick-JSON paste and bulk import UI.
    """
    access_token = clean_token(record.get("access_token") or "")
    refresh_token = clean_token(record.get("refresh_token") or "")
    acc_info = get_jwt_expiry_info(access_token)
    ref_info = get_jwt_expiry_info(refresh_token)

    email = str(record.get("jwt_email") or record.get("email") or "").strip().lower()
    name = str(record.get("name") or (email.split("@")[0] if "@" in email else email) or "").strip()

    item: Dict[str, Any] = {
        "email": email,
        "name": name,
        "access_token": access_token,
        "refresh_token": refresh_token,
    }
    if acc_info.get("exp") is not None:
        item["access_exp"] = acc_info["exp"]
    if ref_info.get("exp") is not None:
        item["refresh_exp"] = ref_info["exp"]
    return item


def build_export_package(
    records: List[Dict[str, Any]],
    include_at_only: bool = False,
) -> Dict[str, Any]:
    """
    Build clean batch exchange JSON package (zero passwords, zero unrelated cookies).
    By default includes only accounts with BOTH access_token & refresh_token ('done_full').
    Set include_at_only=True to also include 'done_at_only' accounts.
    """
    allowed_statuses = {"done_full"}
    if include_at_only:
        allowed_statuses.add("done_at_only")

    exported: List[Dict[str, Any]] = []
    for rec in records:
        if rec.get("status") not in allowed_statuses:
            continue
        if not rec.get("access_token"):
            continue
        exported.append(build_single_export_item(rec))

    return {
        "version": "1.0",
        "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "accounts": exported,
    }
