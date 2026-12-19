import json
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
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
ME_API_URL = "https://vbee.vn/api/v1/me"
ONLINE_API_URL = "https://vbee.vn/api/v1/online"
AUTHS_VERIFY_URL = "https://vbee.vn/api/v1/auths/verify"
DEVICES_CHECK_URL = "https://vbee.vn/api/v1/devices/check"
USER_TTS_URL = "https://vbee.vn/api/v1/user-tts"
DEFAULT_REFRESH_PAYLOAD = {"clientId": "aivoice-web-application"}
MAX_IMPORT_ITEMS = 100
MAX_IMPORT_BYTES = 2 * 1024 * 1024  # 2 MB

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
        self._bg_stop_event = threading.Event()
        self._bg_thread: Optional[threading.Thread] = None
        self._store: Dict[str, Any] = {}
        self._load()

    def _clear_session_cookies(self) -> None:
        """Prevent Vbee Set-Cookie headers from leaking between different accounts in a shared Session."""
        cookies = getattr(self._session, "cookies", None)
        if cookies is not None and hasattr(cookies, "clear"):
            try:
                cookies.clear()
            except Exception:
                pass

    def _default_quota(self) -> int:
        return int(self.config.get("auth", "default_account_quota", 3000) or 3000)

    def _default_refresh_payload(self) -> Dict[str, Any]:
        cfg_payload = self.config.get("auth", "default_refresh_payload", DEFAULT_REFRESH_PAYLOAD)
        if isinstance(cfg_payload, dict) and cfg_payload:
            return dict(cfg_payload)
        return dict(DEFAULT_REFRESH_PAYLOAD)

    def _ensure_profile_quota_fields(self, p: Dict[str, Any]) -> None:
        default_q = self._default_quota()
        if "enabled" not in p:
            p["enabled"] = True
        if "quota_limit" not in p or p["quota_limit"] is None:
            p["quota_limit"] = default_q
        if "quota_remaining" not in p or p["quota_remaining"] is None:
            p["quota_remaining"] = int(p["quota_limit"])
        if "quota_used" not in p or p["quota_used"] is None:
            p["quota_used"] = 0
        if "quota_exhausted" not in p:
            p["quota_exhausted"] = int(p["quota_remaining"]) <= 0
        if "quota_updated_at" not in p:
            p["quota_updated_at"] = ""

    def _default_store(self) -> Dict[str, Any]:
        default_q = self._default_quota()
        return {
            "active_profile_id": "default",
            "profiles": [
                {
                    "id": "default",
                    "name": "Tài khoản mặc định",
                    "access_token": "",
                    "refresh_token": "",
                    "refresh_payload": self._default_refresh_payload(),
                    "enabled": True,
                    "quota_limit": default_q,
                    "quota_remaining": default_q,
                    "quota_used": 0,
                    "quota_exhausted": False,
                    "quota_updated_at": "",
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
                        for prof in data["profiles"]:
                            self._ensure_profile_quota_fields(prof)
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

    def _compute_connection_state(self, p: Dict[str, Any], acc_info: Dict[str, Any], ref_info: Dict[str, Any]) -> tuple[str, str]:
        margin = int(self.config.get("auth", "auto_refresh_margin_seconds", 3600))
        if not p.get("access_token") and not p.get("refresh_token"):
            return "unconfigured", "Chưa cấu hình token"
        if p.get("access_token") and not acc_info.get("is_jwt"):
            return "error", "Access token không đúng định dạng JWT"
        if acc_info["status"] == "expired":
            if p.get("refresh_token") and ref_info["status"] != "expired":
                return "needs_refresh", "Access token hết hạn (có thể tự gia hạn)"
            return "expired", "Token đã hết hạn"
        if acc_info.get("remaining_seconds") is not None and acc_info["remaining_seconds"] <= margin:
            return "expiring_soon", "Sắp hết hạn (sẽ tự gia hạn)"
        if p.get("last_test_ok") is False:
            return "error", "Lỗi xác thực gần nhất"
        return "connected", "Sẵn sàng"

    def list_profiles(self) -> List[Dict[str, Any]]:
        """Return all profiles with masked tokens and JWT expiry metadata."""
        with self._state_lock:
            active_id = self._store.get("active_profile_id")
            result = []
            for p in self._store["profiles"]:
                self._ensure_profile_quota_fields(p)
                acc_info = get_jwt_expiry_info(p.get("access_token"))
                ref_info = get_jwt_expiry_info(p.get("refresh_token"))
                conn_state, conn_label = self._compute_connection_state(p, acc_info, ref_info)
                claims = acc_info.get("claims") or {}
                email = p.get("email") or claims.get("email") or claims.get("username") or ""
                result.append(
                    {
                        "id": p["id"],
                        "name": p["name"],
                        "email": email,
                        "is_active": p["id"] == active_id,
                        "enabled": bool(p.get("enabled", True)),
                        "quota_limit": int(p.get("quota_limit", self._default_quota())),
                        "quota_remaining": int(p.get("quota_remaining", 0)),
                        "quota_used": int(p.get("quota_used", 0)),
                        "quota_exhausted": bool(p.get("quota_exhausted", False)),
                        "quota_updated_at": p.get("quota_updated_at", ""),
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
                )
            return result

    def create_profile(
        self,
        name: str,
        access_token: str = "",
        refresh_token: str = "",
        refresh_payload: Optional[Dict[str, Any]] = None,
        quota_limit: Optional[int] = None,
        quota_remaining: Optional[int] = None,
        enabled: bool = True,
    ) -> Dict[str, Any]:
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("Tên profile không được để trống")
        q_limit = max(0, int(quota_limit if quota_limit is not None else self._default_quota()))
        q_rem = max(0, int(quota_remaining if quota_remaining is not None else q_limit))
        profile = {
            "id": f"prof_{uuid.uuid4().hex[:8]}",
            "name": clean_name,
            "access_token": normalize_raw_token(access_token),
            "refresh_token": normalize_raw_token(refresh_token),
            "refresh_payload": refresh_payload if (isinstance(refresh_payload, dict) and refresh_payload) else self._default_refresh_payload(),
            "enabled": bool(enabled),
            "quota_limit": q_limit,
            "quota_remaining": q_rem,
            "quota_used": 0,
            "quota_exhausted": q_rem <= 0,
            "quota_updated_at": _now_str(),
            "updated_at": _now_str(),
            "last_refresh_at": "",
            "last_test_at": "",
            "last_test_ok": None,
        }
        with self._state_lock:
            self._store["profiles"].append(profile)
            self._save()
        self.logger.log_auth_event("profile_created", "INFO", f"Đã tạo profile mới: {clean_name} (hạn mức {q_rem}/{q_limit})", profile_id=profile["id"])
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

    def bulk_update_enabled(self, profile_ids: List[str], enabled: bool) -> int:
        id_set = {str(x).strip() for x in (profile_ids or []) if str(x).strip()}
        if not id_set:
            raise ValueError("Vui lòng chọn ít nhất 1 tài khoản")
        updated = 0
        with self._state_lock:
            for p in self._store["profiles"]:
                if p["id"] in id_set:
                    self._ensure_profile_quota_fields(p)
                    p["enabled"] = bool(enabled)
                    p["quota_updated_at"] = _now_str()
                    updated += 1
            if updated:
                self._save()
        action_label = "Bật" if enabled else "Tắt"
        self.logger.log_auth_event(
            "bulk_enabled_updated",
            "INFO",
            f"Đã {action_label.lower()} Best-Fit cho {updated} tài khoản",
        )
        return updated

    def bulk_delete_profiles(self, profile_ids: List[str]) -> int:
        id_set = {str(x).strip() for x in (profile_ids or []) if str(x).strip()}
        if not id_set:
            raise ValueError("Vui lòng chọn ít nhất 1 tài khoản để xóa")
        with self._state_lock:
            remaining = [p for p in self._store["profiles"] if p["id"] not in id_set]
            if not remaining:
                raise ValueError("Không thể xóa toàn bộ tài khoản — cần giữ lại ít nhất 1 profile.")
            deleted = len(self._store["profiles"]) - len(remaining)
            if deleted <= 0:
                return 0
            self._store["profiles"] = remaining
            if self._store.get("active_profile_id") not in {p["id"] for p in remaining}:
                self._store["active_profile_id"] = remaining[0]["id"]
            self._save()
        self.logger.log_auth_event(
            "bulk_profiles_deleted",
            "WARNING",
            f"Đã xóa hàng loạt {deleted} profile tài khoản",
        )
        return deleted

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
        quota_limit: Optional[int] = None,
        quota_remaining: Optional[int] = None,
        enabled: Optional[bool] = None,
    ) -> Dict[str, Any]:
        with self._state_lock:
            p = self._find_profile_unlocked(profile_id)
            self._ensure_profile_quota_fields(p)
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
            if quota_limit is not None:
                p["quota_limit"] = max(0, int(quota_limit))
                p["quota_updated_at"] = _now_str()
            if quota_remaining is not None:
                p["quota_remaining"] = max(0, int(quota_remaining))
                p["quota_exhausted"] = p["quota_remaining"] <= 0
                p["quota_updated_at"] = _now_str()
            if enabled is not None:
                p["enabled"] = bool(enabled)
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

    def update_quota(
        self,
        profile_id: str,
        quota_limit: Optional[int] = None,
        quota_remaining: Optional[int] = None,
        enabled: Optional[bool] = None,
        reset_exhausted: bool = False,
    ) -> Dict[str, Any]:
        with self._state_lock:
            p = next((prof for prof in self._store["profiles"] if prof["id"] == profile_id), None)
            if not p:
                raise ValueError("Không tìm thấy profile")
            self._ensure_profile_quota_fields(p)
            if quota_limit is not None:
                p["quota_limit"] = max(0, int(quota_limit))
            if quota_remaining is not None:
                p["quota_remaining"] = max(0, int(quota_remaining))
                p["quota_exhausted"] = p["quota_remaining"] <= 0
            if enabled is not None:
                p["enabled"] = bool(enabled)
            if reset_exhausted:
                p["quota_exhausted"] = False
                if p["quota_remaining"] <= 0:
                    p["quota_remaining"] = int(p["quota_limit"])
            p["quota_updated_at"] = _now_str()
            self._save()
        self.logger.log_auth_event(
            "quota_updated",
            "INFO",
            f"Cập nhật hạn mức '{p['name']}': còn {p['quota_remaining']}/{p['quota_limit']} ký tự (bật={p['enabled']})",
            profile_id=profile_id,
        )
        return self.get_status(profile_id)

    def deduct_quota(self, profile_id: str, chars_used: int) -> None:
        if chars_used <= 0:
            return
        with self._state_lock:
            p = next((prof for prof in self._store["profiles"] if prof["id"] == profile_id), None)
            if not p:
                return
            self._ensure_profile_quota_fields(p)
            p["quota_used"] = int(p.get("quota_used", 0)) + int(chars_used)
            p["quota_remaining"] = max(0, int(p.get("quota_remaining", 0)) - int(chars_used))
            p["quota_exhausted"] = p["quota_remaining"] <= 0
            p["quota_updated_at"] = _now_str()
            self._save()
            name = p["name"]
            rem = p["quota_remaining"]
            lim = p["quota_limit"]
        self.logger.log_auth_event(
            "quota_deducted",
            "INFO",
            f"Tài khoản '{name}' đã dùng {chars_used} ký tự (còn {rem}/{lim})",
            profile_id=profile_id,
        )

    def mark_quota_exhausted(self, profile_id: str, reason: str = "") -> None:
        with self._state_lock:
            p = next((prof for prof in self._store["profiles"] if prof["id"] == profile_id), None)
            if not p:
                return
            self._ensure_profile_quota_fields(p)
            p["quota_remaining"] = 0
            p["quota_exhausted"] = True
            p["quota_updated_at"] = _now_str()
            self._save()
            name = p["name"]
        self.logger.log_auth_event(
            "quota_exhausted",
            "WARNING",
            f"Tài khoản '{name}' đã hết hạn mức ({reason or 'API báo hết ký tự'}) — sẽ tự chuyển sang tài khoản khác",
            profile_id=profile_id,
        )

    def reset_all_quotas(self) -> int:
        with self._state_lock:
            count = 0
            for p in self._store["profiles"]:
                self._ensure_profile_quota_fields(p)
                p["quota_remaining"] = int(p["quota_limit"])
                p["quota_exhausted"] = False
                p["quota_updated_at"] = _now_str()
                count += 1
            self._save()
        self.logger.log_auth_event("quota_reset_all", "INFO", f"Đã nạp lại hạn mức mặc định cho {count} tài khoản")
        return count

    @staticmethod
    def _parse_me_quota(body: Dict[str, Any], default_quota: int = 3000) -> Dict[str, Any]:
        """Parse real remaining quota & limit from GET https://vbee.vn/api/v1/me response."""
        res = body.get("result") if isinstance(body, dict) else None
        if not isinstance(res, dict):
            raise ValueError("Phản hồi /api/v1/me không chứa trường 'result' hợp lệ")

        bonus = int(res.get("bonus_characters") or 0)
        rem_chars = int(res.get("remaining_characters") or 0)
        studio_obj = res.get("studio") if isinstance(res.get("studio"), dict) else {}
        cycle_obj = studio_obj.get("cycle") if isinstance(studio_obj.get("cycle"), dict) else {}
        top_up_obj = studio_obj.get("top_up") if isinstance(studio_obj.get("top_up"), dict) else {}
        custom_obj = studio_obj.get("custom") if isinstance(studio_obj.get("custom"), dict) else {}

        studio_credits = (
            int(cycle_obj.get("remaining_credits") or 0)
            + int(top_up_obj.get("remaining_credits") or 0)
            + int(custom_obj.get("remaining_credits") or 0)
        )
        remaining = max(0, bonus + rem_chars + studio_credits)

        usage_opts = res.get("studio_usage_options") if isinstance(res.get("studio_usage_options"), dict) else {}
        freemium_cfg = usage_opts.get("freemium_config") if isinstance(usage_opts.get("freemium_config"), dict) else {}
        freemium_daily = int(
            freemium_cfg.get("regular_daily_credits")
            or freemium_cfg.get("introductory_daily_credits")
            or 0
        )
        cycle_limit = int(cycle_obj.get("credits_per_cycle") or 0)
        total_studio = int(res.get("total_studio_characters") or 0)
        limit = max(freemium_daily, cycle_limit, total_studio, remaining, int(default_quota or 3000))

        return {
            "quota_remaining": remaining,
            "quota_limit": limit,
            "bonus_characters": bonus,
            "remaining_characters": rem_chars,
            "studio_credits": studio_credits,
            "package_code": str(res.get("package_code") or ""),
            "email": str(res.get("email") or ""),
            "last_reset_to_default_at": str(res.get("last_reset_to_default_at") or ""),
        }

    @staticmethod
    def _needs_daily_online_reset(parsed: Dict[str, Any]) -> bool:
        """
        Vbee performs lazy daily bonus reset when POST /api/v1/online {"isInitial": true} is called.
        Return True if bonus_characters < quota_limit and last_reset_to_default_at is before today (UTC+7).
        """
        if int(parsed.get("quota_remaining") or 0) >= int(parsed.get("quota_limit") or 3000):
            return False
        raw_reset = str(parsed.get("last_reset_to_default_at") or "").strip()
        if not raw_reset:
            return False
        try:
            iso = raw_reset.replace("Z", "+00:00")
            reset_dt = datetime.fromisoformat(iso)
            vn_tz = timezone(timedelta(hours=7))
            reset_vn_date = reset_dt.astimezone(vn_tz).date()
            today_vn_date = datetime.now(vn_tz).date()
            return reset_vn_date < today_vn_date
        except Exception:
            return False

    def sync_quota_from_api(self, profile_id: Optional[str] = None, online_wait_seconds: float = 2.5) -> Dict[str, Any]:
        """Fetch real remaining quota from https://vbee.vn/api/v1/me and persist to profile."""
        with self._state_lock:
            p = self._find_profile_unlocked(profile_id)
            pid = p["id"]
            name = p["name"]
            has_any_token = bool(p.get("access_token") or p.get("refresh_token"))

        if not has_any_token:
            return {
                "ok": False,
                "profile_id": pid,
                "profile_name": name,
                "error": f"Tài khoản '{name}' chưa cấu hình token.",
            }

        timeout = int(self.config.get("queue", "request_timeout_seconds", 20))
        try:
            token = self.get_access_token(auto_refresh=True, profile_id=pid)
        except AuthError as exc:
            return {"ok": False, "profile_id": pid, "profile_name": name, "error": str(exc)}

        last_error = ""
        for attempt in range(2):
            headers = {**VBEE_BASE_HEADERS, "Authorization": f"Bearer {token}"}
            t0 = time.perf_counter()
            try:
                self._clear_session_cookies()
                res = self._session.get(ME_API_URL, headers=headers, timeout=timeout)
                self._clear_session_cookies()
                duration_ms = (time.perf_counter() - t0) * 1000
                try:
                    body = res.json()
                except Exception:
                    body = {"raw_text": res.text[:300]}

                self.logger.log_http(
                    method="GET",
                    endpoint=ME_API_URL,
                    status_code=res.status_code,
                    duration_ms=duration_ms,
                    response_body=body,
                    headers={"Authorization": f"Bearer {token}"},
                )

                if res.status_code == 401 and attempt == 0:
                    try:
                        token = self.refresh_access_token(profile_id=pid, previous_token=token)
                        continue
                    except AuthError as exc:
                        last_error = str(exc)
                        break

                if res.status_code != 200 or not isinstance(body, dict) or body.get("status") != 1:
                    last_error = f"API /me trả về HTTP {res.status_code}"
                    break

                parsed = self._parse_me_quota(body, default_quota=self._default_quota())

                # If Vbee hasn't run today's lazy daily reset yet, run the lightweight Studio wake-up sequence
                if self._needs_daily_online_reset(parsed):
                    before_rem = parsed["quota_remaining"]
                    try:
                        for method_w, url_w, payload_w in (
                            ("GET", AUTHS_VERIFY_URL, None),
                            ("POST", ONLINE_API_URL, {"isInitial": True}),
                            ("POST", DEVICES_CHECK_URL, {}),
                            ("GET", USER_TTS_URL, None),
                        ):
                            self._clear_session_cookies()
                            if method_w == "GET":
                                w_res = self._session.get(url_w, headers=headers, timeout=timeout)
                            else:
                                w_res = self._session.post(url_w, json=payload_w, headers=headers, timeout=timeout)
                            self._clear_session_cookies()
                            self.logger.log_http(
                                method=method_w,
                                endpoint=url_w,
                                status_code=getattr(w_res, "status_code", None),
                                duration_ms=0.0,
                                request_payload=payload_w,
                                headers={"Authorization": f"Bearer {token}"},
                            )

                        if online_wait_seconds > 0:
                            time.sleep(online_wait_seconds)
                        self._clear_session_cookies()
                        res2 = self._session.get(ME_API_URL, headers=headers, timeout=timeout)
                        self._clear_session_cookies()
                        if res2.status_code == 200:
                            body2 = res2.json()
                            if isinstance(body2, dict) and body2.get("status") == 1:
                                parsed = self._parse_me_quota(body2, default_quota=self._default_quota())
                                if parsed["quota_remaining"] > before_rem:
                                    self.logger.log_auth_event(
                                        "daily_reset_triggered",
                                        "SUCCESS",
                                        f"Đã đánh thức cấp điểm mới hằng ngày cho '{name}' ({before_rem:,} -> {parsed['quota_remaining']:,})",
                                        profile_id=pid,
                                    )
                    except Exception:
                        pass

                with self._state_lock:
                    prof = self._find_profile_unlocked(pid)
                    self._ensure_profile_quota_fields(prof)
                    prof["quota_remaining"] = parsed["quota_remaining"]
                    prof["quota_limit"] = parsed["quota_limit"]
                    prof["quota_exhausted"] = parsed["quota_remaining"] <= 0
                    prof["quota_updated_at"] = _now_str()
                    prof["last_test_at"] = _now_str()
                    prof["last_test_ok"] = True
                    if parsed["package_code"]:
                        prof["package_code"] = parsed["package_code"]
                    if parsed["email"] and not prof.get("email"):
                        prof["email"] = parsed["email"]
                    self._save()

                msg = (
                    f"Đồng bộ hạn mức '{name}' từ Vbee API: còn "
                    f"{parsed['quota_remaining']:,}/{parsed['quota_limit']:,}"
                    + (f" ({parsed['package_code']})" if parsed["package_code"] else "")
                )
                self.logger.log_auth_event("quota_synced", "SUCCESS", msg, profile_id=pid, details=parsed)
                return {
                    "ok": True,
                    "profile_id": pid,
                    "profile_name": name,
                    "message": msg,
                    **parsed,
                }
            except requests.RequestException as exc:
                last_error = f"Lỗi kết nối tới {ME_API_URL}: {exc}"
                break
            except Exception as exc:
                last_error = str(exc)
                break

        self.logger.log_auth_event(
            "quota_sync_failed",
            "WARNING",
            f"Không thể đồng bộ hạn mức '{name}' từ Vbee API: {last_error}",
            profile_id=pid,
        )
        return {"ok": False, "profile_id": pid, "profile_name": name, "error": last_error}

    def sync_all_quotas_from_api(self, profile_ids: Optional[List[str]] = None) -> Dict[str, Any]:
        """Sync real remaining quota from https://vbee.vn/api/v1/me for all (or selected) profiles."""
        filter_set = {str(x).strip() for x in profile_ids if str(x).strip()} if profile_ids else None
        with self._state_lock:
            target_profiles = [
                (p["id"], p["name"], bool(p.get("access_token") or p.get("refresh_token")))
                for p in self._store["profiles"]
                if filter_set is None or p["id"] in filter_set
            ]

        synced = 0
        failed = 0
        skipped = 0
        results: List[Dict[str, Any]] = []
        for pid, name, has_token in target_profiles:
            if not has_token:
                skipped += 1
                results.append({"ok": False, "skipped": True, "profile_id": pid, "profile_name": name, "error": "Chưa có token"})
                continue
            r = self.sync_quota_from_api(profile_id=pid)
            results.append(r)
            if r.get("ok"):
                synced += 1
            else:
                failed += 1

        return {
            "synced": synced,
            "failed": failed,
            "skipped": skipped,
            "total": len(target_profiles),
            "results": results,
        }

    def test_all_connections(self, profile_ids: Optional[List[str]] = None) -> Dict[str, Any]:
        """Test connection for all (or selected) configured profiles and log progress."""
        filter_set = {str(x).strip() for x in profile_ids if str(x).strip()} if profile_ids else None
        with self._state_lock:
            profiles = [
                (p["id"], p["name"], bool(p.get("access_token")))
                for p in self._store["profiles"]
                if filter_set is None or p["id"] in filter_set
            ]

        self.logger.log_auth_event(
            "bulk_test_start",
            "INFO",
            f"Bắt đầu kiểm tra kết nối hàng loạt cho {len(profiles)} tài khoản...",
        )
        ok_count = 0
        fail_count = 0
        skip_count = 0
        results: List[Dict[str, Any]] = []

        for pid, name, has_access in profiles:
            if not has_access:
                skip_count += 1
                results.append({"ok": False, "skipped": True, "profile_id": pid, "profile_name": name, "message": "Chưa có access_token"})
                continue
            r = self.test_connection(profile_id=pid)
            results.append({"profile_id": pid, "profile_name": name, **r})
            if r.get("ok"):
                ok_count += 1
            else:
                fail_count += 1

        level = "SUCCESS" if fail_count == 0 else "WARNING"
        self.logger.log_auth_event(
            "bulk_test_done",
            level,
            f"Hoàn tất kiểm tra kết nối: {ok_count} thành công, {fail_count} lỗi, {skip_count} bỏ qua.",
        )
        return {
            "succeeded": ok_count,
            "failed": fail_count,
            "skipped": skip_count,
            "total": len(profiles),
            "results": results,
        }

    def refresh_all_tokens(self) -> Dict[str, Any]:
        """Force-refresh access tokens for all profiles that have a refresh_token."""
        with self._state_lock:
            profiles = [
                (p["id"], p["name"], bool(p.get("refresh_token")))
                for p in self._store["profiles"]
            ]

        self.logger.log_auth_event(
            "bulk_refresh_start",
            "INFO",
            f"Bắt đầu làm mới token hàng loạt cho {len(profiles)} tài khoản...",
        )
        ok_count = 0
        fail_count = 0
        skip_count = 0
        results: List[Dict[str, Any]] = []

        for pid, name, has_refresh in profiles:
            if not has_refresh:
                skip_count += 1
                results.append({"ok": False, "skipped": True, "profile_id": pid, "profile_name": name, "error": "Chưa có refresh_token"})
                continue
            try:
                self.refresh_access_token(profile_id=pid, force=True)
                ok_count += 1
                results.append({"ok": True, "profile_id": pid, "profile_name": name})
            except AuthError as exc:
                fail_count += 1
                results.append({"ok": False, "profile_id": pid, "profile_name": name, "error": str(exc)})
            except Exception as exc:
                fail_count += 1
                results.append({"ok": False, "profile_id": pid, "profile_name": name, "error": str(exc)})

        level = "SUCCESS" if fail_count == 0 else "WARNING"
        self.logger.log_auth_event(
            "bulk_refresh_done",
            level,
            f"Hoàn tất làm mới token hàng loạt: {ok_count} thành công, {fail_count} lỗi, {skip_count} bỏ qua.",
        )
        return {
            "succeeded": ok_count,
            "failed": fail_count,
            "skipped": skip_count,
            "total": len(profiles),
            "results": results,
        }

    def _is_profile_eligible(self, p: Dict[str, Any], exclude_ids: Optional[set] = None) -> bool:
        self._ensure_profile_quota_fields(p)
        if exclude_ids and p["id"] in exclude_ids:
            return False
        if not p.get("enabled", True):
            return False
        if p.get("quota_exhausted", False) or int(p.get("quota_remaining", 0)) <= 0:
            return False
        has_token = bool(p.get("access_token") or p.get("refresh_token"))
        if not has_token:
            return False
        # Skip if access_token is expired and there is no valid refresh_token
        acc_info = get_jwt_expiry_info(p.get("access_token"))
        ref_info = get_jwt_expiry_info(p.get("refresh_token"))
        if acc_info["status"] == "expired":
            if not p.get("refresh_token") or ref_info["status"] == "expired":
                return False
        return True

    def select_profile_for_chars(
        self,
        char_count: int,
        exclude_ids: Optional[set] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Best-Fit bin-packing account selection:
        Pick the enabled, non-exhausted account with valid token whose remaining quota >= char_count
        and has the SMALLEST sufficient quota_remaining (so leftover quota on partially used accounts
        is consumed first, preserving fresh accounts for larger chunks).
        """
        with self._state_lock:
            candidates = []
            for p in self._store["profiles"]:
                if not self._is_profile_eligible(p, exclude_ids=exclude_ids):
                    continue
                rem = int(p.get("quota_remaining", 0))
                if rem >= char_count:
                    candidates.append((rem, p["id"], p["name"]))
            if not candidates:
                return None
            # Sort ascending by remaining quota (tightest fit first)
            candidates.sort(key=lambda item: item[0])
            best_rem, best_id, best_name = candidates[0]
            return {"id": best_id, "name": best_name, "quota_remaining": best_rem}

    def get_best_available_profile(self, exclude_ids: Optional[set] = None) -> Optional[Dict[str, Any]]:
        """
        Return the eligible account with the LARGEST remaining quota.
        Used by adaptive quota chunking when no single account has enough quota for a full 3000-char chunk.
        """
        with self._state_lock:
            candidates = []
            for p in self._store["profiles"]:
                if not self._is_profile_eligible(p, exclude_ids=exclude_ids):
                    continue
                rem = int(p.get("quota_remaining", 0))
                candidates.append((rem, p["id"], p["name"]))
            if not candidates:
                return None
            candidates.sort(key=lambda item: item[0], reverse=True)
            best_rem, best_id, best_name = candidates[0]
            return {"id": best_id, "name": best_name, "quota_remaining": best_rem}

    def get_quota_summary(self) -> Dict[str, Any]:
        with self._state_lock:
            total_profiles = len(self._store["profiles"])
            eligible_count = 0
            total_limit = 0
            total_remaining = 0
            max_single = 0
            for p in self._store["profiles"]:
                self._ensure_profile_quota_fields(p)
                total_limit += int(p.get("quota_limit", 0))
                if self._is_profile_eligible(p):
                    eligible_count += 1
                    rem = int(p.get("quota_remaining", 0))
                    total_remaining += rem
                    max_single = max(max_single, rem)
            return {
                "total_profiles": total_profiles,
                "eligible_profiles": eligible_count,
                "total_limit": total_limit,
                "total_remaining": total_remaining,
                "max_single_remaining": max_single,
            }

    def get_status(self, profile_id: Optional[str] = None) -> Dict[str, Any]:
        with self._state_lock:
            p = self._find_profile_unlocked(profile_id)
            acc_info = get_jwt_expiry_info(p.get("access_token"))
            ref_info = get_jwt_expiry_info(p.get("refresh_token"))
            margin = int(self.config.get("auth", "auto_refresh_margin_seconds", 3600))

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

            self._ensure_profile_quota_fields(p)
            return {
                "profile_id": p["id"],
                "profile_name": p["name"],
                "enabled": bool(p.get("enabled", True)),
                "quota_limit": int(p.get("quota_limit", self._default_quota())),
                "quota_remaining": int(p.get("quota_remaining", 0)),
                "quota_used": int(p.get("quota_used", 0)),
                "quota_exhausted": bool(p.get("quota_exhausted", False)),
                "quota_updated_at": p.get("quota_updated_at", ""),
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

    def start_background_refresher(self, interval_seconds: int = 300) -> None:
        """Start a lightweight daemon thread that proactively refreshes tokens <= 1h before expiry."""
        if self._bg_thread is not None and self._bg_thread.is_alive():
            return
        self._bg_stop_event.clear()

        def _loop() -> None:
            # Wait briefly after boot so server startup completes cleanly
            if self._bg_stop_event.wait(15):
                return
            while not self._bg_stop_event.is_set():
                try:
                    self.refresh_expiring_profiles()
                except Exception:
                    pass
                self._bg_stop_event.wait(max(30, int(interval_seconds)))

        self._bg_thread = threading.Thread(target=_loop, name="vbee-token-refresher", daemon=True)
        self._bg_thread.start()

    def stop_background_refresher(self) -> None:
        self._bg_stop_event.set()

    def refresh_expiring_profiles(self) -> Dict[str, int]:
        """Proactively refresh all enabled profiles whose access_token is within the auto-refresh margin (default 1h)."""
        margin = int(self.config.get("auth", "auto_refresh_margin_seconds", 3600))
        candidates: List[tuple[str, str, str]] = []
        with self._state_lock:
            for p in self._store["profiles"]:
                self._ensure_profile_quota_fields(p)
                if not p.get("enabled", True):
                    continue
                ref_tok = p.get("refresh_token", "")
                if not ref_tok:
                    continue
                ref_info = get_jwt_expiry_info(ref_tok)
                if ref_info.get("is_jwt") and ref_info.get("expired"):
                    continue
                acc_tok = p.get("access_token", "")
                acc_info = get_jwt_expiry_info(acc_tok)
                rem = acc_info.get("remaining_seconds")
                if not acc_tok or acc_info.get("expired") or (rem is not None and rem <= margin):
                    candidates.append((p["id"], p["name"], acc_tok))

        refreshed = 0
        failed = 0
        for pid, name, prev_tok in candidates:
            try:
                self.logger.log_auth_event(
                    "bg_proactive_refresh",
                    "INFO",
                    f"Tự động gia hạn ngầm cho '{name}' (access_token còn <= {margin // 60} phút hoặc đã hết hạn)",
                    profile_id=pid,
                )
                self.refresh_access_token(profile_id=pid, previous_token=prev_tok)
                refreshed += 1
            except Exception as exc:
                failed += 1
                self.logger.log_auth_event(
                    "bg_proactive_refresh_failed",
                    "WARNING",
                    f"Gia hạn ngầm thất bại cho '{name}': {exc}",
                    profile_id=pid,
                )
        return {"checked": len(candidates), "refreshed": refreshed, "failed": failed}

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
        margin = int(self.config.get("auth", "auto_refresh_margin_seconds", 3600))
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
                refresh_payload = p.get("refresh_payload") or self._default_refresh_payload()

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
            req_headers = {**VBEE_BASE_HEADERS, "Cookie": f"aivoice_refresh_token={refresh_tok}"}
            t0 = time.perf_counter()
            status_code = None
            resp_json: Any = None
            err_msg: Optional[str] = None

            try:
                self._clear_session_cookies()
                res = self._session.post(
                    REFRESH_URL,
                    json=refresh_payload or {},
                    headers=req_headers,
                    cookies=cookies,
                    timeout=timeout,
                )
                self._clear_session_cookies()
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

                new_acc_info = get_jwt_expiry_info(new_access)
                new_email = str((new_acc_info.get("claims") or {}).get("email") or "").strip().lower()
                old_acc_info = get_jwt_expiry_info(current_access)
                old_email = str((old_acc_info.get("claims") or {}).get("email") or "").strip().lower()

                with self._state_lock:
                    p = self._find_profile_unlocked(pid)
                    expected_email = str(p.get("email") or old_email or "").strip().lower()
                    if expected_email and new_email and new_email != expected_email:
                        raise AuthError(
                            f"Phản hồi refresh-token trả về sai tài khoản ({new_email} != {expected_email}) — đã chặn ghi đè!"
                        )
                    p["access_token"] = new_access
                    p["refresh_token"] = new_refresh
                    p["last_refresh_at"] = _now_str()
                    p["updated_at"] = _now_str()
                    p["last_test_ok"] = True
                    if new_email and not p.get("email"):
                        p["email"] = new_email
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
            self._clear_session_cookies()
            res = self._session.get(TEST_API_URL, headers=headers, timeout=timeout)
            self._clear_session_cookies()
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

    # --- Safe Bulk Import (Preview + Atomic Merge Commit) ---

    @staticmethod
    def _extract_import_entries(raw_payload: Any) -> List[Any]:
        """Accept exchange package, array, or single refresh-token/account object."""
        if isinstance(raw_payload, str):
            raw_text = raw_payload.strip()
            if len(raw_text.encode("utf-8")) > MAX_IMPORT_BYTES:
                raise ValueError("Dữ liệu nhập vượt quá giới hạn 2 MB.")
            try:
                raw_payload = json.loads(raw_text)
            except Exception as exc:
                raise ValueError(f"Nội dung JSON không hợp lệ: {exc}") from exc

        entries: List[Any]
        if isinstance(raw_payload, list):
            entries = raw_payload
        elif isinstance(raw_payload, dict):
            list_key = None
            for k in ("accounts", "profiles", "items", "tokens", "data"):
                if isinstance(raw_payload.get(k), list):
                    list_key = k
                    break
            if list_key is not None:
                entries = raw_payload[list_key]
            elif isinstance(raw_payload.get("result"), dict) and (
                raw_payload["result"].get("access_token")
                or raw_payload["result"].get("accessToken")
                or raw_payload["result"].get("refresh_token")
                or raw_payload["result"].get("refreshToken")
            ):
                entries = [raw_payload["result"]]
            elif any(
                k in raw_payload
                for k in ("access_token", "accessToken", "refresh_token", "refreshToken", "email", "name", "label")
            ):
                entries = [raw_payload]
            else:
                raise ValueError("Không tìm thấy danh sách tài khoản (accounts) hoặc thông tin token hợp lệ trong JSON.")
        else:
            raise ValueError("Gói dữ liệu nhập phải là JSON object hoặc JSON array.")

        if not entries:
            raise ValueError("Danh sách tài khoản trong gói dữ liệu đang trống.")
        if len(entries) > MAX_IMPORT_ITEMS:
            raise ValueError(f"Mỗi lần nhập chỉ hỗ trợ tối đa {MAX_IMPORT_ITEMS} tài khoản (hiện có {len(entries)}).")
        return entries

    def _build_existing_lookup_unlocked(self) -> tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
        by_email: Dict[str, Dict[str, Any]] = {}
        by_name: Dict[str, Dict[str, Any]] = {}
        for p in self._store["profiles"]:
            acc_info = get_jwt_expiry_info(p.get("access_token"))
            claims = acc_info.get("claims") or {}
            em = str(p.get("email") or claims.get("email") or claims.get("username") or "").strip().lower()
            if em and "@" in em and em not in by_email:
                by_email[em] = p
            nm = str(p.get("name") or "").strip().lower()
            if nm and nm not in by_name:
                by_name[nm] = p
        return by_email, by_name

    def _analyze_import_item(
        self,
        index: int,
        raw_item: Any,
        by_email: Dict[str, Dict[str, Any]],
        by_name: Dict[str, Dict[str, Any]],
    ) -> Dict[str, Any]:
        if not isinstance(raw_item, dict):
            return {
                "index": index,
                "category": "error",
                "action": "skip",
                "selectable": False,
                "default_selected": False,
                "error": "Mục dữ liệu không phải đối tượng JSON hợp lệ",
                "warnings": [],
                "warning_codes": [],
                "name": f"Mục #{index + 1}",
                "email": "",
                "declared_email": "",
                "jwt_email": "",
                "access_token_masked": "",
                "refresh_token_masked": "",
                "access_info": get_jwt_expiry_info(""),
                "refresh_info": get_jwt_expiry_info(""),
                "matched_profile_id": None,
                "matched_profile_name": None,
                "_sanitized": None,
            }

        src = raw_item.get("result") if isinstance(raw_item.get("result"), dict) else raw_item
        raw_access = src.get("access_token") or src.get("accessToken") or ""
        raw_refresh = src.get("refresh_token") or src.get("refreshToken") or ""
        access_tok = normalize_raw_token(str(raw_access)) if raw_access is not None else ""
        refresh_tok = normalize_raw_token(str(raw_refresh)) if raw_refresh is not None else ""

        declared_email = str(src.get("email") or raw_item.get("email") or "").strip().lower()
        raw_name = str(
            src.get("name")
            or src.get("label")
            or src.get("profile_name")
            or raw_item.get("name")
            or raw_item.get("label")
            or ""
        ).strip()
        refresh_payload = src.get("refresh_payload") or src.get("refreshPayload")
        if not isinstance(refresh_payload, dict):
            refresh_payload = None

        quota_limit = src.get("quota_limit")
        quota_remaining = src.get("quota_remaining")
        enabled_val = src.get("enabled")

        if not access_tok and not refresh_tok:
            return {
                "index": index,
                "category": "error",
                "action": "skip",
                "selectable": False,
                "default_selected": False,
                "error": "Thiếu cả access_token và refresh_token",
                "warnings": [],
                "warning_codes": [],
                "name": raw_name or declared_email or f"Mục #{index + 1}",
                "email": declared_email,
                "declared_email": declared_email,
                "jwt_email": "",
                "access_token_masked": "",
                "refresh_token_masked": "",
                "access_info": get_jwt_expiry_info(""),
                "refresh_info": get_jwt_expiry_info(""),
                "matched_profile_id": None,
                "matched_profile_name": None,
                "_sanitized": None,
            }

        acc_info = get_jwt_expiry_info(access_tok)
        ref_info = get_jwt_expiry_info(refresh_tok)
        acc_claims = acc_info.get("claims") or {}
        ref_claims = ref_info.get("claims") or {}
        jwt_email = str(
            acc_claims.get("email")
            or acc_claims.get("username")
            or ref_claims.get("email")
            or ref_claims.get("username")
            or ""
        ).strip().lower()

        warnings: List[str] = []
        warning_codes: List[str] = []
        default_selected = True

        if access_tok and not acc_info.get("is_jwt"):
            warning_codes.append("invalid_jwt")
            warnings.append("Access Token không đúng định dạng JWT")
            default_selected = False
        elif access_tok and acc_info.get("expired"):
            warning_codes.append("access_expired")
            warnings.append("Access Token đã hết hạn")

        if not refresh_tok:
            warning_codes.append("missing_refresh_token")
            warnings.append("Thiếu Refresh Token (không thể tự gia hạn)")
        elif ref_info.get("is_jwt") and ref_info.get("expired"):
            warning_codes.append("refresh_expired")
            warnings.append("Refresh Token đã hết hạn")

        if declared_email and jwt_email and declared_email != jwt_email:
            warning_codes.append("email_mismatch")
            warnings.append(f"Lệch email (khai báo: {declared_email}, JWT: {jwt_email})")
            default_selected = False

        effective_email = jwt_email or declared_email
        suggested_name = raw_name or (
            effective_email.split("@")[0] if "@" in effective_email else (effective_email or f"Profile {index + 1}")
        )

        matched = None
        if effective_email and effective_email in by_email:
            matched = by_email[effective_email]
        elif suggested_name.strip().lower() in by_name:
            matched = by_name[suggested_name.strip().lower()]

        action = "update" if matched else "create"
        category = "warning" if warning_codes else action

        sanitized = {
            "name": suggested_name,
            "has_explicit_name": bool(raw_name),
            "email": effective_email,
            "access_token": access_tok,
            "refresh_token": refresh_tok,
            "refresh_payload": refresh_payload,
            "quota_limit": int(quota_limit) if isinstance(quota_limit, (int, float)) else None,
            "quota_remaining": int(quota_remaining) if isinstance(quota_remaining, (int, float)) else None,
            "enabled": bool(enabled_val) if isinstance(enabled_val, bool) else None,
        }

        return {
            "index": index,
            "category": category,
            "action": action,
            "selectable": True,
            "default_selected": default_selected,
            "error": "",
            "warnings": warnings,
            "warning_codes": warning_codes,
            "name": suggested_name,
            "email": effective_email,
            "declared_email": declared_email,
            "jwt_email": jwt_email,
            "access_token_masked": mask_token(access_tok),
            "refresh_token_masked": mask_token(refresh_tok),
            "access_info": acc_info,
            "refresh_info": ref_info,
            "matched_profile_id": matched["id"] if matched else None,
            "matched_profile_name": matched["name"] if matched else None,
            "_sanitized": sanitized,
        }

    def preview_import_tokens(self, raw_payload: Any) -> Dict[str, Any]:
        entries = self._extract_import_entries(raw_payload)
        with self._state_lock:
            by_email, by_name = self._build_existing_lookup_unlocked()
            analyzed = [self._analyze_import_item(i, item, by_email, by_name) for i, item in enumerate(entries)]

        counts = {"total": len(analyzed), "create": 0, "update": 0, "warning": 0, "error": 0}
        public_items = []
        for row in analyzed:
            counts[row["category"]] += 1
            pub = {k: v for k, v in row.items() if k != "_sanitized"}
            public_items.append(pub)

        return {"counts": counts, "items": public_items}

    def commit_import_tokens(
        self,
        raw_payload: Any,
        conflict_mode: str = "update_tokens_only",
        selected_indices: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        valid_modes = {"update_tokens_only", "skip_existing", "update_all"}
        mode = conflict_mode if conflict_mode in valid_modes else "update_tokens_only"
        entries = self._extract_import_entries(raw_payload)
        selected_set = {int(i) for i in selected_indices} if selected_indices is not None else None

        created = 0
        updated = 0
        skipped = 0
        errors = 0
        affected_ids: List[str] = []
        affected_labels: List[str] = []

        with self._state_lock:
            by_email, by_name = self._build_existing_lookup_unlocked()
            now = _now_str()
            default_q = self._default_quota()

            for i, raw_item in enumerate(entries):
                row = self._analyze_import_item(i, raw_item, by_email, by_name)
                if not row["selectable"] or row["_sanitized"] is None:
                    errors += 1
                    continue
                if selected_set is not None and i not in selected_set:
                    skipped += 1
                    continue
                if selected_set is None and not row["default_selected"]:
                    skipped += 1
                    continue

                san = row["_sanitized"]
                matched_id = row["matched_profile_id"]

                if matched_id:
                    if mode == "skip_existing":
                        skipped += 1
                        continue
                    prof = next((p for p in self._store["profiles"] if p["id"] == matched_id), None)
                    if not prof:
                        skipped += 1
                        continue
                    self._ensure_profile_quota_fields(prof)
                    if san["access_token"]:
                        prof["access_token"] = san["access_token"]
                    if san["refresh_token"]:
                        prof["refresh_token"] = san["refresh_token"]
                    if san["refresh_payload"]:
                        prof["refresh_payload"] = san["refresh_payload"]
                    elif not prof.get("refresh_payload"):
                        prof["refresh_payload"] = self._default_refresh_payload()
                    if san["email"] and not prof.get("email"):
                        prof["email"] = san["email"]
                    if mode == "update_all":
                        if san["has_explicit_name"] and san["name"]:
                            prof["name"] = san["name"]
                        if san["quota_limit"] is not None:
                            prof["quota_limit"] = max(0, san["quota_limit"])
                        if san["quota_remaining"] is not None:
                            prof["quota_remaining"] = max(0, san["quota_remaining"])
                            prof["quota_exhausted"] = prof["quota_remaining"] <= 0
                        if san["enabled"] is not None:
                            prof["enabled"] = san["enabled"]
                    prof["updated_at"] = now
                    prof["last_test_ok"] = None
                    updated += 1
                    affected_ids.append(prof["id"])
                    affected_labels.append(f"{prof['name']} ({mask_token(prof.get('access_token'))})")
                else:
                    q_limit = max(0, san["quota_limit"] if san["quota_limit"] is not None else default_q)
                    q_rem = max(0, san["quota_remaining"] if san["quota_remaining"] is not None else q_limit)
                    new_prof = {
                        "id": f"prof_{uuid.uuid4().hex[:8]}",
                        "name": san["name"],
                        "email": san["email"],
                        "access_token": san["access_token"],
                        "refresh_token": san["refresh_token"],
                        "refresh_payload": san["refresh_payload"] if (isinstance(san["refresh_payload"], dict) and san["refresh_payload"]) else self._default_refresh_payload(),
                        "enabled": san["enabled"] if san["enabled"] is not None else True,
                        "quota_limit": q_limit,
                        "quota_remaining": q_rem,
                        "quota_used": 0,
                        "quota_exhausted": q_rem <= 0,
                        "quota_updated_at": now,
                        "updated_at": now,
                        "last_refresh_at": "",
                        "last_test_at": "",
                        "last_test_ok": None,
                    }
                    self._store["profiles"].append(new_prof)
                    if san["email"]:
                        by_email[san["email"]] = new_prof
                    by_name[san["name"].strip().lower()] = new_prof
                    created += 1
                    affected_ids.append(new_prof["id"])
                    affected_labels.append(f"{new_prof['name']} ({mask_token(new_prof.get('access_token'))})")

            if created > 0 or updated > 0:
                self._save()

        summary = {"created": created, "updated": updated, "skipped": skipped, "errors": errors}
        msg = (
            f"Nhập hàng loạt hoàn tất (chế độ: {mode}): "
            f"{created} thêm mới, {updated} cập nhật, {skipped} bỏ qua, {errors} lỗi."
        )
        self.logger.log_auth_event(
            "bulk_import_done",
            "SUCCESS" if (created + updated) > 0 else "INFO",
            msg,
            details={"mode": mode, "summary": summary, "affected": affected_labels[:25]},
        )
        return {
            "ok": True,
            "message": msg,
            "conflict_mode": mode,
            "summary": summary,
            "affected_profile_ids": affected_ids,
            "quota_summary": self.get_quota_summary(),
        }
