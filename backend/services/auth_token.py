import json
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

from backend.config_manager import ConfigManager
from backend.services.logger_service import LoggerService
from backend.utils.security import (
    atomic_write_json,
    get_jwt_expiry_info,
    mask_token,
    normalize_raw_token,
)

REFRESH_URL = "https://accounts.vbee.vn/api/v1/auth/refresh-token"
TEST_API_URL = "https://vbee.vn/api/v1/requests?type=STUDIO,DUBBING&limit=1"

VBEE_BASE_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Content-Type": "application/json",
    "Origin": "https://studio.vbee.vn",
    "Referer": "https://studio.vbee.vn/",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/159.0.0.0 Safari/537.36 Edg/159.0.0.0"
    ),
}


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class AuthError(RuntimeError):
    """Raised when authentication/token refresh fails."""


class AuthTokenManager:
    """
    Multi-profile Vbee/Keycloak token manager:
    - Atomic JSON persistence in data/tokens.json (separate from code)
    - Local JWT exp inspection for access_token & refresh_token
    - Thread-safe mutex lock preventing overlapping refresh requests
    - Proactive refresh before expiry & reactive refresh on 401
    """

    def __init__(
        self,
        tokens_path: Path,
        config: ConfigManager,
        logger: LoggerService,
        http_session: Optional[requests.Session] = None,
    ):
        self.tokens_path = tokens_path
        self.config = config
        self.logger = logger
        self._session = http_session or requests.Session()
        self._state_lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self._store: Dict[str, Any] = {}
        self._load()

    def _default_store(self) -> Dict[str, Any]:
        return {
            "active_profile_id": "default",
            "profiles": [
                {
                    "id": "default",
                    "name": "Tài khoản mặc định",
                    "access_token": "",
                    "refresh_token": "",
                    "refresh_payload": self.config.get("auth", "default_refresh_payload", {}),
                    "updated_at": "",
                    "last_refresh_at": "",
                    "last_test_at": "",
                    "last_test_ok": None,
                }
            ],
        }

    def _load(self) -> None:
        with self._state_lock:
            if self.tokens_path.exists():
                try:
                    with open(self.tokens_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if isinstance(data, dict) and isinstance(data.get("profiles"), list) and data["profiles"]:
                        self._store = data
                        self.logger.log_auth_event(
                            "token_loaded",
                            "INFO",
                            f"Đã nạp {len(data['profiles'])} profile token từ {self.tokens_path.name}",
                        )
                        return
                except Exception as exc:
                    self.logger.log_auth_event(
                        "token_load_error",
                        "WARNING",
                        f"Không thể đọc file token ({exc}), khởi tạo cấu trúc mặc định",
                    )
            self._store = self._default_store()
            self._save()

    def _save(self) -> None:
        with self._state_lock:
            atomic_write_json(self.tokens_path, self._store)

    def _find_profile_unlocked(self, profile_id: Optional[str] = None) -> Dict[str, Any]:
        pid = profile_id or self._store.get("active_profile_id")
        for p in self._store["profiles"]:
            if p["id"] == pid:
                return p
        return self._store["profiles"][0]

    def list_profiles(self) -> List[Dict[str, Any]]:
        """Return all profiles with masked tokens and JWT expiry metadata."""
        with self._state_lock:
            active_id = self._store.get("active_profile_id")
            result = []
            for p in self._store["profiles"]:
                acc_info = get_jwt_expiry_info(p.get("access_token"))
                ref_info = get_jwt_expiry_info(p.get("refresh_token"))
                result.append(
                    {
                        "id": p["id"],
                        "name": p["name"],
                        "is_active": p["id"] == active_id,
                        "access_token_masked": mask_token(p.get("access_token")),
                        "refresh_token_masked": mask_token(p.get("refresh_token")),
                        "has_access_token": bool(p.get("access_token")),
                        "has_refresh_token": bool(p.get("refresh_token")),
                        "refresh_payload": p.get("refresh_payload", {}),
                        "access_info": acc_info,
                        "refresh_info": ref_info,
                        "updated_at": p.get("updated_at", ""),
                        "last_refresh_at": p.get("last_refresh_at", ""),
                        "last_test_at": p.get("last_test_at", ""),
                        "last_test_ok": p.get("last_test_ok"),
                    }
                )
            return result

    def create_profile(
        self,
        name: str,
        access_token: str = "",
        refresh_token: str = "",
        refresh_payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("Tên profile không được để trống")
        profile = {
            "id": f"prof_{uuid.uuid4().hex[:8]}",
            "name": clean_name,
            "access_token": normalize_raw_token(access_token),
            "refresh_token": normalize_raw_token(refresh_token),
            "refresh_payload": refresh_payload if isinstance(refresh_payload, dict) else {},
            "updated_at": _now_str(),
            "last_refresh_at": "",
            "last_test_at": "",
            "last_test_ok": None,
        }
        with self._state_lock:
            self._store["profiles"].append(profile)
            self._save()
        self.logger.log_auth_event("profile_created", "INFO", f"Đã tạo profile mới: {clean_name}", profile_id=profile["id"])
        return self.get_status(profile["id"])

    def delete_profile(self, profile_id: str) -> bool:
        with self._state_lock:
            if len(self._store["profiles"]) <= 1:
                raise ValueError("Không thể xóa profile cuối cùng")
            before = len(self._store["profiles"])
            self._store["profiles"] = [p for p in self._store["profiles"] if p["id"] != profile_id]
            if len(self._store["profiles"]) == before:
                return False
            if self._store.get("active_profile_id") == profile_id:
                self._store["active_profile_id"] = self._store["profiles"][0]["id"]
            self._save()
        self.logger.log_auth_event("profile_deleted", "WARNING", f"Đã xóa profile {profile_id}", profile_id=profile_id)
        return True

    def activate_profile(self, profile_id: str) -> Dict[str, Any]:
        with self._state_lock:
            found = next((p for p in self._store["profiles"] if p["id"] == profile_id), None)
            if not found:
                raise ValueError("Không tìm thấy profile")
            self._store["active_profile_id"] = profile_id
            self._save()
        self.logger.log_auth_event(
            "profile_activated",
            "INFO",
            f"Đã chuyển sang profile: {found['name']}",
            profile_id=profile_id,
        )
        return self.get_status(profile_id)

    def update_tokens(
        self,
        access_token: Optional[str] = None,
        refresh_token: Optional[str] = None,
        refresh_payload: Optional[Dict[str, Any]] = None,
        name: Optional[str] = None,
        profile_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._state_lock:
            p = self._find_profile_unlocked(profile_id)
            if name is not None and name.strip():
                p["name"] = name.strip()
            if access_token is not None:
                p["access_token"] = normalize_raw_token(access_token)
            if refresh_token is not None:
                p["refresh_token"] = normalize_raw_token(refresh_token)
            if refresh_payload is not None:
                if not isinstance(refresh_payload, dict):
                    raise ValueError("refresh_payload phải là JSON object")
                p["refresh_payload"] = refresh_payload
            p["updated_at"] = _now_str()
            p["last_test_ok"] = None
            self._save()
            pid = p["id"]
            acc_info = get_jwt_expiry_info(p.get("access_token"))

        self.logger.log_auth_event(
            "token_updated",
            "SUCCESS",
            f"Đã cập nhật token cho profile '{p['name']}' (trạng thái access_token: {acc_info['status']})",
            profile_id=pid,
            details={"access_exp": acc_info.get("exp"), "remaining_seconds": acc_info.get("remaining_seconds")},
        )
        return self.get_status(pid)

    def get_status(self, profile_id: Optional[str] = None) -> Dict[str, Any]:
        with self._state_lock:
            p = self._find_profile_unlocked(profile_id)
            acc_info = get_jwt_expiry_info(p.get("access_token"))
            ref_info = get_jwt_expiry_info(p.get("refresh_token"))
            margin = int(self.config.get("auth", "auto_refresh_margin_seconds", 600))

            if not p.get("access_token") and not p.get("refresh_token"):
                conn_state = "unconfigured"
                conn_label = "Chưa cấu hình token"
            elif acc_info["status"] == "expired":
                if p.get("refresh_token") and ref_info["status"] != "expired":
                    conn_state = "needs_refresh"
                    conn_label = "Access token hết hạn (có thể tự gia hạn)"
                else:
                    conn_state = "expired"
                    conn_label = "Token đã hết hạn"
            elif acc_info.get("remaining_seconds") is not None and acc_info["remaining_seconds"] <= margin:
                conn_state = "expiring_soon"
                conn_label = "Sắp hết hạn (sẽ tự gia hạn)"
            else:
                conn_state = "connected" if p.get("last_test_ok") is not False else "error"
                conn_label = "Sẵn sàng" if conn_state == "connected" else "Lỗi xác thực gần nhất"

            return {
                "profile_id": p["id"],
                "profile_name": p["name"],
                "connection_state": conn_state,
                "connection_label": conn_label,
                "access_token_masked": mask_token(p.get("access_token")),
                "refresh_token_masked": mask_token(p.get("refresh_token")),
                "has_access_token": bool(p.get("access_token")),
                "has_refresh_token": bool(p.get("refresh_token")),
                "refresh_payload": p.get("refresh_payload", {}),
                "access_info": acc_info,
                "refresh_info": ref_info,
                "updated_at": p.get("updated_at", ""),
                "last_refresh_at": p.get("last_refresh_at", ""),
                "last_test_at": p.get("last_test_at", ""),
                "last_test_ok": p.get("last_test_ok"),
            }

    def get_access_token(self, auto_refresh: bool = True, profile_id: Optional[str] = None) -> str:
        """
        Return a valid raw access_token (without 'Bearer ' prefix).
        Proactively refreshes if expired or within auto_refresh_margin_seconds.
        """
        with self._state_lock:
            p = self._find_profile_unlocked(profile_id)
            pid = p["id"]
            token = p.get("access_token", "")
            refresh_tok = p.get("refresh_token", "")

        acc_info = get_jwt_expiry_info(token)
        margin = int(self.config.get("auth", "auto_refresh_margin_seconds", 600))
        needs_refresh = (
            not token
            or acc_info["expired"]
            or (acc_info.get("remaining_seconds") is not None and acc_info["remaining_seconds"] <= margin)
        )

        if needs_refresh and auto_refresh and refresh_tok:
            self.logger.log_auth_event(
                "proactive_refresh",
                "INFO",
                "Access token sắp/đã hết hạn — chủ động gia hạn trước khi gửi yêu cầu",
                profile_id=pid,
            )
            return self.refresh_access_token(profile_id=pid, previous_token=token)

        if not token:
            raise AuthError("Chưa cấu hình Access Token. Vui lòng vào mục 'Quản lý Token' để dán token.")
        return token

    def get_bearer_header(self, auto_refresh: bool = True, profile_id: Optional[str] = None) -> str:
        return f"Bearer {self.get_access_token(auto_refresh=auto_refresh, profile_id=profile_id)}"

    def refresh_access_token(
        self,
        profile_id: Optional[str] = None,
        previous_token: Optional[str] = None,
        force: bool = False,
    ) -> str:
        """
        Refresh access_token via https://accounts.vbee.vn/api/v1/auth/refresh-token
        following test_refreshtoken.py. Protected by _refresh_lock mutex so parallel workers
        never fire duplicate refresh requests.
        """
        with self._refresh_lock:
            with self._state_lock:
                p = self._find_profile_unlocked(profile_id)
                pid = p["id"]
                current_access = p.get("access_token", "")
                refresh_tok = p.get("refresh_token", "")
                refresh_payload = p.get("refresh_payload", {})

            # Double-checked locking: if another thread already refreshed while we waited, reuse it
            if not force and previous_token and current_access and current_access != previous_token:
                acc_info = get_jwt_expiry_info(current_access)
                if not acc_info["expired"]:
                    self.logger.log_auth_event(
                        "refresh_reused",
                        "INFO",
                        "Tái sử dụng access_token vừa được luồng khác gia hạn thành công",
                        profile_id=pid,
                    )
                    return current_access

            if not refresh_tok:
                raise AuthError("Chưa có refresh_token để tự động gia hạn. Vui lòng cập nhật token mới.")

            timeout = int(self.config.get("queue", "request_timeout_seconds", 20))
            cookies = {"aivoice_refresh_token": refresh_tok}
            t0 = time.perf_counter()
            status_code = None
            resp_json: Any = None
            err_msg: Optional[str] = None

            try:
                res = self._session.post(
                    REFRESH_URL,
                    json=refresh_payload or {},
                    headers=dict(VBEE_BASE_HEADERS),
                    cookies=cookies,
                    timeout=timeout,
                )
                status_code = res.status_code
                try:
                    resp_json = res.json()
                except Exception:
                    resp_json = {"raw_text": res.text[:400]}

                duration_ms = (time.perf_counter() - t0) * 1000
                self.logger.log_http(
                    method="POST",
                    endpoint=REFRESH_URL,
                    status_code=status_code,
                    duration_ms=duration_ms,
                    request_payload=refresh_payload or {},
                    response_body=resp_json,
                    headers={"Cookie": f"aivoice_refresh_token={refresh_tok}"},
                )

                if status_code >= 400 or not isinstance(resp_json, dict) or resp_json.get("status") != 1:
                    raise AuthError(
                        f"Không thể làm mới token (HTTP {status_code}). "
                        f"Có thể refresh_token đã hết hạn (quá 30 ngày) hoặc refresh_payload chưa khớp. "
                        f"Chi tiết: {resp_json}"
                    )

                result = resp_json.get("result") or {}
                new_access = normalize_raw_token(result.get("access_token", ""))
                if not new_access:
                    raise AuthError("Phản hồi refresh-token không chứa access_token mới")

                new_refresh = (
                    result.get("refresh_token")
                    or res.cookies.get("aivoice_refresh_token")
                    or refresh_tok
                )
                new_refresh = normalize_raw_token(new_refresh)

                with self._state_lock:
                    p = self._find_profile_unlocked(pid)
                    p["access_token"] = new_access
                    p["refresh_token"] = new_refresh
                    p["last_refresh_at"] = _now_str()
                    p["updated_at"] = _now_str()
                    p["last_test_ok"] = True
                    self._save()

                acc_info = get_jwt_expiry_info(new_access)
                self.logger.log_auth_event(
                    "refresh_success",
                    "SUCCESS",
                    "Gia hạn access_token và refresh_token thành công!",
                    profile_id=pid,
                    details={"remaining_seconds": acc_info.get("remaining_seconds")},
                )
                return new_access

            except AuthError as exc:
                err_msg = str(exc)
                self.logger.log_auth_event("refresh_failed", "ERROR", err_msg, profile_id=pid)
                raise
            except requests.RequestException as exc:
                duration_ms = (time.perf_counter() - t0) * 1000
                err_msg = f"Lỗi kết nối khi gọi refresh-token: {exc}"
                self.logger.log_http(
                    method="POST",
                    endpoint=REFRESH_URL,
                    status_code=status_code,
                    duration_ms=duration_ms,
                    request_payload=refresh_payload or {},
                    error=err_msg,
                )
                self.logger.log_auth_event("refresh_network_error", "ERROR", err_msg, profile_id=pid)
                raise AuthError(err_msg) from exc

    def test_connection(self, profile_id: Optional[str] = None) -> Dict[str, Any]:
        """Verify active access_token against Vbee requests list endpoint."""
        with self._state_lock:
            p = self._find_profile_unlocked(profile_id)
            pid = p["id"]
            token = p.get("access_token", "")

        if not token:
            return {
                "ok": False,
                "status_code": None,
                "message": "Chưa có access_token để kiểm tra.",
            }

        headers = {**VBEE_BASE_HEADERS, "Authorization": f"Bearer {token}"}
        timeout = int(self.config.get("queue", "request_timeout_seconds", 20))
        t0 = time.perf_counter()
        try:
            res = self._session.get(TEST_API_URL, headers=headers, timeout=timeout)
            duration_ms = (time.perf_counter() - t0) * 1000
            try:
                body = res.json()
            except Exception:
                body = {"raw_text": res.text[:300]}

            self.logger.log_http(
                method="GET",
                endpoint=TEST_API_URL,
                status_code=res.status_code,
                duration_ms=duration_ms,
                response_body=body,
                headers={"Authorization": f"Bearer {token}"},
            )

            ok = res.status_code == 200 and isinstance(body, dict) and body.get("status") == 1
            with self._state_lock:
                p = self._find_profile_unlocked(pid)
                p["last_test_at"] = _now_str()
                p["last_test_ok"] = ok
                self._save()

            if ok:
                msg = f"Kết nối Vbee API thành công ({round(duration_ms)} ms)."
                self.logger.log_auth_event("test_success", "SUCCESS", msg, profile_id=pid)
            elif res.status_code == 401:
                msg = "Token bị từ chối (401 Unauthorized). Hãy bấm 'Làm mới token ngay' hoặc dán token mới."
                self.logger.log_auth_event("test_unauthorized", "WARNING", msg, profile_id=pid)
            else:
                msg = f"Vbee API phản hồi bất thường (HTTP {res.status_code})."
                self.logger.log_auth_event("test_failed", "WARNING", msg, profile_id=pid)

            return {
                "ok": ok,
                "status_code": res.status_code,
                "duration_ms": round(duration_ms, 1),
                "message": msg,
            }
        except requests.RequestException as exc:
            duration_ms = (time.perf_counter() - t0) * 1000
            msg = f"Không thể kết nối tới Vbee API: {exc}"
            self.logger.log_http(
                method="GET",
                endpoint=TEST_API_URL,
                status_code=None,
                duration_ms=duration_ms,
                error=msg,
            )
            self.logger.log_auth_event("test_error", "ERROR", msg, profile_id=pid)
            return {"ok": False, "status_code": None, "message": msg}
