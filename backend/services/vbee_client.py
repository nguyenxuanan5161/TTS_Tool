import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import requests

from backend.config_manager import ConfigManager
from backend.services.auth_token import AuthError, AuthTokenManager, VBEE_BASE_HEADERS
from backend.services.logger_service import LoggerService

SYNTHESIS_URL = "https://vbee.vn/api/v1/synthesis"
PROGRESS_URL_TPL = "https://vbee.vn/api/v1/requests/{request_id}/progress"
REQUESTS_LIST_URL = "https://vbee.vn/api/v1/requests?type=STUDIO,DUBBING&limit=10"


class JobCancelledError(RuntimeError):
    """Raised when a job is cancelled mid-execution."""


class VbeeAPIError(RuntimeError):
    """Raised when Vbee API returns a non-recoverable error."""


class QuotaExceededError(VbeeAPIError):
    """Raised when a Vbee account has insufficient character quota / limit."""


_QUOTA_ERROR_KEYWORDS = (
    "quota",
    "character",
    "characters",
    "hết ký tự",
    "không đủ ký tự",
    "không đủ",
    "hạn mức",
    "credit",
    "insufficient",
    "limit exceeded",
    "exceeded",
    "balance",
)


def _is_quota_error(status_code: int, body: Any) -> bool:
    if status_code in (402, 403):
        return True
    text = str(body or "").lower()
    return any(kw in text for kw in _QUOTA_ERROR_KEYWORDS)


class VbeeClient:
    """
    Vbee TTS API client faithfully implementing the workflow in test.py:
    1. POST https://vbee.vn/api/v1/synthesis
    2. Initial wait (Lambda warmup)
    3. Poll GET https://vbee.vn/api/v1/requests/{request_id}/progress
    4. Fallback poll GET https://vbee.vn/api/v1/requests?type=STUDIO,DUBBING&limit=10
    5. Download MP3 directly from S3 audio_link

    Enhanced with:
    - Automatic 401 -> Keycloak refresh -> retry (bounded by max_401_retries)
    - Exponential backoff retry on transient 5xx / timeout / network errors
    - Redacted HTTP Inspector logging
    - Cancellable sleep/polling
    """

    def __init__(
        self,
        auth_manager: AuthTokenManager,
        config: ConfigManager,
        logger: LoggerService,
        http_session: Optional[requests.Session] = None,
    ):
        self.auth = auth_manager
        self.config = config
        self.logger = logger
        self._session = http_session or requests.Session()

    def _cancellable_sleep(self, seconds: float, is_cancelled: Optional[Callable[[], bool]] = None) -> None:
        end = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < end:
            if is_cancelled and is_cancelled():
                raise JobCancelledError("Tác vụ đã bị hủy bởi người dùng")
            time.sleep(min(0.25, max(0.0, end - time.monotonic())))

    def _request_with_auth_and_retry(
        self,
        method: str,
        url: str,
        json_payload: Optional[Dict[str, Any]] = None,
        job_id: Optional[str] = None,
        profile_id: Optional[str] = None,
        is_cancelled: Optional[Callable[[], bool]] = None,
    ) -> requests.Response:
        max_retries = int(self.config.get("queue", "max_retries", 3))
        base_delay = float(self.config.get("queue", "retry_base_delay", 2.0))
        timeout = int(self.config.get("queue", "request_timeout_seconds", 20))
        max_401_retries = int(self.config.get("auth", "max_401_retries", 1))

        auth_retries_used = 0
        transient_attempt = 0

        while True:
            if is_cancelled and is_cancelled():
                raise JobCancelledError("Tác vụ đã bị hủy bởi người dùng")

            raw_token = self.auth.get_access_token(auto_refresh=True, profile_id=profile_id)
            headers = {**VBEE_BASE_HEADERS, "Authorization": f"Bearer {raw_token}"}
            t0 = time.perf_counter()

            try:
                res = self._session.request(
                    method=method,
                    url=url,
                    json=json_payload,
                    headers=headers,
                    timeout=timeout,
                )
                duration_ms = (time.perf_counter() - t0) * 1000
                try:
                    parsed_body: Any = res.json()
                except Exception:
                    parsed_body = {"raw_text": res.text[:350]}

                self.logger.log_http(
                    method=method,
                    endpoint=url,
                    status_code=res.status_code,
                    duration_ms=duration_ms,
                    request_payload=json_payload,
                    response_body=parsed_body,
                    headers={"Authorization": f"Bearer {raw_token}"},
                    job_id=job_id,
                )

                # Handle 401 Unauthorized -> refresh token & retry (bounded)
                if res.status_code == 401:
                    if auth_retries_used < max_401_retries:
                        auth_retries_used += 1
                        self.logger.warning(
                            "VbeeClient",
                            f"Gặp 401 Unauthorized ({url}) — tự động làm mới token lần {auth_retries_used}/{max_401_retries}",
                            job_id=job_id,
                        )
                        self.auth.refresh_access_token(profile_id=profile_id, previous_token=raw_token)
                        continue
                    raise AuthError(
                        "Token đã hết hạn hoặc bị từ chối (401 Unauthorized) sau khi đã thử làm mới."
                    )

                # Retry transient 5xx / 429 errors with exponential backoff
                if res.status_code in (429, 500, 502, 503, 504):
                    if transient_attempt < max_retries:
                        delay = base_delay * (2 ** transient_attempt)
                        transient_attempt += 1
                        self.logger.warning(
                            "VbeeClient",
                            f"Server trả HTTP {res.status_code}, thử lại lần {transient_attempt}/{max_retries} sau {delay:.1f}s",
                            job_id=job_id,
                        )
                        self._cancellable_sleep(delay, is_cancelled)
                        continue
                    raise VbeeAPIError(f"Vbee server lỗi tạm thời HTTP {res.status_code}: {parsed_body}")

                return res

            except (requests.Timeout, requests.ConnectionError) as exc:
                duration_ms = (time.perf_counter() - t0) * 1000
                self.logger.log_http(
                    method=method,
                    endpoint=url,
                    status_code=None,
                    duration_ms=duration_ms,
                    request_payload=json_payload,
                    error=str(exc),
                    job_id=job_id,
                )
                if transient_attempt < max_retries:
                    delay = base_delay * (2 ** transient_attempt)
                    transient_attempt += 1
                    self.logger.warning(
                        "VbeeClient",
                        f"Lỗi mạng/timeout ({exc}), thử lại lần {transient_attempt}/{max_retries} sau {delay:.1f}s",
                        job_id=job_id,
                    )
                    self._cancellable_sleep(delay, is_cancelled)
                    continue
                raise VbeeAPIError(f"Mất kết nối hoặc quá thời gian phản hồi tới Vbee API: {exc}") from exc

    def synthesize_chunk(
        self,
        text: str,
        output_path: Path,
        voice_code: str,
        speed: float = 1.0,
        audio_type: str = "mp3",
        bitrate: int = 128,
        client_pause: Optional[Dict[str, float]] = None,
        job_id: Optional[str] = None,
        profile_id: Optional[str] = None,
        on_status: Optional[Callable[[str, int, str], None]] = None,
        on_poll: Optional[Callable[[int, int, str], None]] = None,
        is_cancelled: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """
        Execute full Vbee synthesis lifecycle for a single text chunk and save to output_path.
        """
        pause_cfg = client_pause or self.config.get(
            "tts",
            "client_pause",
            {"sentenceBreak": 0.45, "mediumBreak": 0.25, "majorBreak": 0.3, "paragraphBreak": 0.6},
        )
        payload = {
            "text": text,
            "voiceCode": voice_code,
            "audioType": audio_type,
            "bitrate": int(bitrate),
            "speed": float(speed),
            "clientPause": pause_cfg,
            "source": {"kind": "text"},
            "title": text[:50],
        }

        if on_status:
            on_status("sending", 5, "Đang gửi yêu cầu synthesis tới Vbee...")

        res = self._request_with_auth_and_retry(
            "POST",
            SYNTHESIS_URL,
            json_payload=payload,
            job_id=job_id,
            profile_id=profile_id,
            is_cancelled=is_cancelled,
        )

        try:
            res_data = res.json()
        except Exception as exc:
            raise VbeeAPIError(f"API synthesis trả về dữ liệu không phải JSON (HTTP {res.status_code})") from exc

        if res_data.get("status") != 1:
            if _is_quota_error(res.status_code, res_data):
                raise QuotaExceededError(f"Tài khoản hết hạn mức ký tự: {res_data}")
            raise VbeeAPIError(f"Lỗi tạo synthesis: {res_data}")

        request_id = (res_data.get("result") or {}).get("request_id")
        if not request_id:
            raise VbeeAPIError(f"Không tìm thấy request_id trong phản hồi: {res_data}")

        self.logger.info("VbeeClient", f"Đã gửi synthesis thành công -> request_id: {request_id}", job_id=job_id)

        # Initial wait for AWS Lambda warmup (same as test.py)
        initial_wait = float(self.config.get("queue", "initial_wait_seconds", 10.0))
        if on_status:
            on_status("rendering", 10, f"Đang khởi tạo render (ID: {request_id})...")
        self._cancellable_sleep(initial_wait, is_cancelled)

        # Poll progress endpoint
        poll_interval = float(self.config.get("queue", "poll_interval_seconds", 2.0))
        max_polls = int(self.config.get("queue", "max_poll_attempts", 30))
        progress_url = PROGRESS_URL_TPL.format(request_id=request_id)
        audio_link: Optional[str] = None
        poll_count = 0

        for attempt in range(1, max_polls + 1):
            poll_count = attempt
            prog_res_obj = self._request_with_auth_and_retry(
                "GET",
                progress_url,
                job_id=job_id,
                profile_id=profile_id,
                is_cancelled=is_cancelled,
            )
            try:
                prog_res = prog_res_obj.json()
            except Exception as exc:
                raise VbeeAPIError(f"API progress trả về dữ liệu không phải JSON: {exc}") from exc

            prog_data = prog_res.get("result") if isinstance(prog_res.get("result"), dict) else prog_res
            status = str(prog_data.get("status") or "")
            progress_val = int(prog_data.get("progress") or 0)

            if on_poll:
                on_poll(attempt, progress_val, status)
            if on_status:
                on_status("rendering", max(10, min(95, progress_val)), f"Đang render {progress_val}% ({status or 'PROCESSING'})")

            if status == "SUCCESS" or progress_val >= 100:
                audio_link = prog_data.get("audio_link") or prog_data.get("url")
                break
            if status in ("FAILED", "ERROR"):
                raise VbeeAPIError(f"Server Vbee báo lỗi render: {prog_res}")

            self._cancellable_sleep(poll_interval, is_cancelled)
        else:
            raise TimeoutError(f"Quá thời gian chờ render ({max_polls} lần kiểm tra) cho ID: {request_id}")

        # Fallback: poll requests list endpoint if progress didn't include audio_link
        if not audio_link:
            fallback_attempts = int(self.config.get("queue", "fallback_list_attempts", 10))
            if on_status:
                on_status("rendering", 96, "Đang lấy đường dẫn tải âm thanh từ danh sách requests...")
            for _ in range(fallback_attempts):
                self._cancellable_sleep(poll_interval, is_cancelled)
                list_res_obj = self._request_with_auth_and_retry(
                    "GET",
                    REQUESTS_LIST_URL,
                    job_id=job_id,
                    profile_id=profile_id,
                    is_cancelled=is_cancelled,
                )
                try:
                    list_res = list_res_obj.json()
                except Exception:
                    continue
                items = (list_res.get("result") or {}).get("requests") or []
                matched = next((item for item in items if item.get("id") == request_id), None)
                if matched and matched.get("audio_link"):
                    audio_link = matched["audio_link"]
                    break

        if not audio_link:
            raise VbeeAPIError(f"Đã render xong nhưng chưa nhận được audio_link cho ID: {request_id}")

        # Download audio directly from Amazon S3
        if on_status:
            on_status("rendering", 98, "Đang tải file âm thanh về máy...")

        dl_timeout = int(self.config.get("queue", "download_timeout_seconds", 45))
        t0 = time.perf_counter()
        dl_res = self._session.get(audio_link, timeout=dl_timeout)
        duration_ms = (time.perf_counter() - t0) * 1000
        self.logger.log_http(
            method="GET",
            endpoint=audio_link,
            status_code=dl_res.status_code,
            duration_ms=duration_ms,
            response_body={"bytes": len(dl_res.content)},
            job_id=job_id,
        )
        if dl_res.status_code >= 400 or not dl_res.content:
            raise VbeeAPIError(f"Không thể tải file âm thanh từ S3 (HTTP {dl_res.status_code})")

        output_path.parent.mkdir(parents=True, exist_ok=True)
        with open(output_path, "wb") as f:
            f.write(dl_res.content)

        return {
            "request_id": request_id,
            "audio_link": audio_link,
            "file_path": str(output_path),
            "file_size": len(dl_res.content),
            "poll_count": poll_count,
        }
