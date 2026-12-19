import json
import shutil
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from backend.utils.security import get_jwt_expiry_info, mask_token, redact_text
from harvester.parser import build_export_package, build_single_export_item, clean_token, parse_accounts_text

VBEE_STUDIO_URL = "https://studio.vbee.vn/studio/text-to-speech"

_BLOCKED_TRACKER_DOMAINS = (
    "google-analytics.com",
    "googletagmanager.com",
    "connect.facebook.net",
    "posthog.com",
    "hotjar.com",
    "clarity.ms",
    "doubleclick.net",
)


def _now_str() -> str:
    return datetime.now().strftime("%H:%M:%S")


class HarvesterSessionManager:
    """
    Local semi-automatic Vbee token collector:
    - Holds email/password strictly in RAM for the active session (never persisted to disk or logs).
    - Opens a visible ephemeral browser context per account, auto-fills email & password,
      and pauses for the human user to complete Cloudflare Turnstile and click Login.
    - Passively captures access_token (Bearer header / JSON) & refresh_token (cookie / JSON),
      verifies JWT email & expiry, then closes the ephemeral context WITHOUT logging out.
    """

    def __init__(self, temp_dir: Optional[Path] = None):
        self.temp_dir = temp_dir or (Path(__file__).resolve().parent.parent / "harvester_temp")
        self._lock = threading.RLock()
        self._accounts: List[Dict[str, Any]] = []
        self._logs: List[Dict[str, str]] = []
        self._running = False
        self._stop_event = threading.Event()
        self._skip_event = threading.Event()
        self._active_id: Optional[str] = None
        self._worker_thread: Optional[threading.Thread] = None
        self._browser_channel: str = "auto"

    def _log(self, level: str, message: str) -> None:
        safe_msg = redact_text(message)
        entry = {"time": _now_str(), "level": level.upper(), "message": safe_msg}
        with self._lock:
            self._logs.append(entry)
            if len(self._logs) > 300:
                self._logs = self._logs[-300:]

    def load_accounts(self, raw_text: str, append: bool = False) -> Dict[str, Any]:
        parsed = parse_accounts_text(raw_text)
        if not parsed:
            raise ValueError("Không tìm thấy dòng tài khoản hợp lệ nào (định dạng: email|mat_khau hoặc CSV).")

        with self._lock:
            if not append:
                if self._running:
                    raise ValueError("Vui lòng dừng phiên đang chạy trước khi thay thế danh sách.")
                self._accounts = []
            existing_emails = {a["email"].lower() for a in self._accounts}
            added = 0
            for item in parsed:
                if item["email"].lower() in existing_emails:
                    continue
                existing_emails.add(item["email"].lower())
                self._accounts.append(
                    {
                        "id": f"harv_{uuid.uuid4().hex[:8]}",
                        "email": item["email"],
                        "password": item["password"],  # RAM-only, never returned in get_state() or exports
                        "name": item["name"],
                        "status": "pending",
                        "status_detail": "Chờ thu thập",
                        "access_token": "",
                        "refresh_token": "",
                        "jwt_email": "",
                        "access_info": get_jwt_expiry_info(""),
                        "refresh_info": get_jwt_expiry_info(""),
                        "email_mismatch": False,
                        "captured_at": "",
                    }
                )
                added += 1
        self._log("INFO", f"Đã nạp {added} tài khoản vào phiên thu thập (mật khẩu chỉ giữ trong RAM).")
        return {"added": added, "total": len(self._accounts)}

    def get_state(self) -> Dict[str, Any]:
        """Return safe UI state (passwords omitted, tokens masked)."""
        with self._lock:
            rows = []
            counts = {
                "total": len(self._accounts),
                "pending": 0,
                "running": 0,
                "done_full": 0,
                "done_at_only": 0,
                "mismatch": 0,
                "failed": 0,
                "skipped": 0,
            }
            for a in self._accounts:
                st = a["status"]
                if st in counts:
                    counts[st] += 1
                rows.append(
                    {
                        "id": a["id"],
                        "email": a["email"],
                        "name": a["name"],
                        "status": st,
                        "status_detail": a["status_detail"],
                        "jwt_email": a["jwt_email"],
                        "email_mismatch": a["email_mismatch"],
                        "has_access_token": bool(a["access_token"]),
                        "has_refresh_token": bool(a["refresh_token"]),
                        "access_token_masked": mask_token(a["access_token"]),
                        "refresh_token_masked": mask_token(a["refresh_token"]),
                        "access_info": get_jwt_expiry_info(a["access_token"]),
                        "refresh_info": get_jwt_expiry_info(a["refresh_token"]),
                        "captured_at": a["captured_at"],
                    }
                )
            return {
                "running": self._running,
                "active_id": self._active_id,
                "counts": counts,
                "accounts": rows,
                "logs": list(self._logs[-100:]),
            }

    def record_captured_tokens(
        self,
        account_id: str,
        access_token: str,
        refresh_token: str = "",
    ) -> Dict[str, Any]:
        """Verify JWT email & expiry and update account record cleanly."""
        at = clean_token(access_token)
        rt = clean_token(refresh_token)
        acc_info = get_jwt_expiry_info(at)
        ref_info = get_jwt_expiry_info(rt)
        claims = acc_info.get("claims") or {}
        jwt_email = str(claims.get("email") or claims.get("username") or "").strip().lower()

        with self._lock:
            acc = next((a for a in self._accounts if a["id"] == account_id), None)
            if not acc:
                raise ValueError("Không tìm thấy tài khoản trong phiên.")

            declared = acc["email"].strip().lower()
            mismatch = bool(jwt_email and declared and jwt_email != declared)

            acc["access_token"] = at
            acc["refresh_token"] = rt
            acc["jwt_email"] = jwt_email
            acc["access_info"] = acc_info
            acc["refresh_info"] = ref_info
            acc["email_mismatch"] = mismatch
            acc["captured_at"] = _now_str()

            if not at or not acc_info.get("is_jwt"):
                acc["status"] = "failed"
                acc["status_detail"] = "Access token bắt được không hợp lệ"
            elif mismatch:
                acc["status"] = "mismatch"
                acc["status_detail"] = f"Lệch email (khai báo: {declared}, JWT: {jwt_email})"
            elif rt:
                acc["status"] = "done_full"
                acc["status_detail"] = "Đủ cả AT & RT"
            else:
                acc["status"] = "done_at_only"
                acc["status_detail"] = "Chỉ có AT (thiếu Refresh Token)"

            status_summary = f"{acc['email']} -> {acc['status_detail']} (AT: {mask_token(at)})"

        self._log("SUCCESS" if acc["status"] == "done_full" else "WARNING", status_summary)
        return {"status": acc["status"], "status_detail": acc["status_detail"], "email_mismatch": mismatch}

    def export_single(self, account_id: str) -> Dict[str, Any]:
        with self._lock:
            acc = next((a for a in self._accounts if a["id"] == account_id), None)
            if not acc:
                raise ValueError("Không tìm thấy tài khoản.")
            if not acc.get("access_token"):
                raise ValueError("Tài khoản này chưa có access_token để xuất.")
            pkg = build_single_export_item(acc)
        self._log("INFO", f"Đã xuất JSON 1 tài khoản cho {acc['email']} (đã loại bỏ mật khẩu).")
        return pkg

    def export_batch(self, include_at_only: bool = False) -> Dict[str, Any]:
        with self._lock:
            pkg = build_export_package(self._accounts, include_at_only=include_at_only)
        if not pkg["accounts"]:
            raise ValueError("Chưa có tài khoản nào đủ điều kiện để xuất JSON.")
        self._log(
            "INFO",
            f"Đã xuất gói JSON nguyên lô gồm {len(pkg['accounts'])} tài khoản (include_at_only={include_at_only}, không kèm mật khẩu).",
        )
        return pkg

    def wipe_session(self) -> Dict[str, Any]:
        """Stop active run, wipe all RAM credentials/tokens/logs, and delete temp folder."""
        self.stop()
        with self._lock:
            cleared_count = len(self._accounts)
            for a in self._accounts:
                a["password"] = ""
                a["access_token"] = ""
                a["refresh_token"] = ""
            self._accounts = []
            self._logs = []
            self._active_id = None

        removed_files = 0
        if self.temp_dir.exists():
            for child in self.temp_dir.iterdir():
                try:
                    if child.is_dir():
                        shutil.rmtree(child, ignore_errors=True)
                    else:
                        child.unlink(missing_ok=True)
                    removed_files += 1
                except Exception:
                    pass
        return {"cleared_accounts": cleared_count, "removed_temp_items": removed_files}

    def skip_current(self) -> None:
        self._skip_event.set()

    def stop(self) -> None:
        self._stop_event.set()
        self._skip_event.set()

    def start(
        self,
        account_ids: Optional[List[str]] = None,
        browser_channel: str = "auto",
        collector_fn: Optional[Callable[[Dict[str, Any]], Dict[str, str]]] = None,
    ) -> Dict[str, Any]:
        """Start sequential semi-automatic harvesting in a background thread."""
        with self._lock:
            if self._running:
                raise ValueError("Phiên thu thập đang chạy rồi.")
            id_set = set(account_ids) if account_ids else None
            targets = [
                a["id"]
                for a in self._accounts
                if (id_set is None and a["status"] in ("pending", "failed", "skipped"))
                or (id_set is not None and a["id"] in id_set)
            ]
            if not targets:
                raise ValueError("Không có tài khoản nào cần thu thập.")
            self._running = True
            self._browser_channel = browser_channel or "auto"
            self._stop_event.clear()
            self._skip_event.clear()

        self._worker_thread = threading.Thread(
            target=self._run_loop,
            args=(targets, collector_fn),
            daemon=True,
        )
        self._worker_thread.start()
        return {"started": True, "queued": len(targets)}

    def _launch_playwright_browser(self, p: Any) -> Any:
        channels = ["msedge", "chrome", None] if self._browser_channel == "auto" else [self._browser_channel, None]
        launch_args = [
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-sync",
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-default-apps",
            "--disable-features=Translate",
            "--metrics-recording-only",
            "--window-size=1180,820",
        ]
        last_err = None
        for ch in channels:
            try:
                kwargs: Dict[str, Any] = {
                    "headless": False,
                    "args": launch_args,
                }
                if ch:
                    kwargs["channel"] = ch
                return p.chromium.launch(**kwargs)
            except Exception as exc:
                last_err = exc
                continue
        raise RuntimeError(f"Không thể khởi chạy trình duyệt (Edge/Chrome/Chromium): {last_err}")

    def _harvest_one_with_playwright(self, browser: Any, acc: Dict[str, Any]) -> Dict[str, str]:
        """
        Open a fresh ephemeral browser context for 1 account, auto-fill email & password,
        and wait for the human user to complete Cloudflare Turnstile and click Login.
        """
        captured = {"access_token": "", "refresh_token": ""}
        at_captured_at: List[float] = []

        context = browser.new_context(no_viewport=True)

        # Block heavy 3rd-party analytics/trackers & media to speed up load (never touch vbee.vn or cloudflare.com)
        def _route_filter(route: Any) -> None:
            try:
                req = route.request
                url_l = (req.url or "").lower()
                if req.resource_type == "media" or any(dom in url_l for dom in _BLOCKED_TRACKER_DOMAINS):
                    route.abort()
                    return
            except Exception:
                pass
            route.continue_()

        try:
            context.route("**/*", _route_filter)
        except Exception:
            pass

        page = context.new_page()

        def _on_request(req: Any) -> None:
            try:
                url = req.url or ""
                if "vbee.vn/api/" in url:
                    auth_h = req.headers.get("authorization") or req.headers.get("Authorization") or ""
                    if auth_h.lower().startswith("bearer "):
                        tok = clean_token(auth_h)
                        if tok.startswith("eyJ") and not captured["access_token"]:
                            captured["access_token"] = tok
                            at_captured_at.append(time.time())
            except Exception:
                pass

        def _on_response(res: Any) -> None:
            try:
                url = res.url or ""
                if "accounts.vbee.vn/api/" in url or "vbee.vn/api/" in url:
                    ct = (res.headers.get("content-type") or "").lower()
                    if "application/json" in ct:
                        body = res.json()
                        if isinstance(body, dict):
                            r = body.get("result") if isinstance(body.get("result"), dict) else body
                            at = r.get("access_token") or r.get("accessToken")
                            rt = r.get("refresh_token") or r.get("refreshToken")
                            if at and isinstance(at, str) and at.startswith("eyJ"):
                                captured["access_token"] = clean_token(at)
                                if not at_captured_at:
                                    at_captured_at.append(time.time())
                            if rt and isinstance(rt, str):
                                captured["refresh_token"] = clean_token(rt)
            except Exception:
                pass

        context.on("request", _on_request)
        context.on("response", _on_response)

        try:
            page.goto(VBEE_STUDIO_URL, wait_until="domcontentloaded", timeout=45000)

            # Auto-fill email & password ONLY (never touch Cloudflare Turnstile or submit button)
            filled = False
            last_cookie_check = 0.0
            deadline = time.time() + 180  # 3 minutes per account for human Turnstile + login
            while time.time() < deadline:
                if self._stop_event.is_set() or self._skip_event.is_set():
                    break
                if page.is_closed():
                    break

                if not filled:
                    try:
                        email_loc = page.locator(
                            'input[type="email"], input[name="email"], input[placeholder*="Email" i], input[placeholder*="điện thoại" i]'
                        ).first
                        pwd_loc = page.locator('input[type="password"], input[name="password"]').first
                        if email_loc.count() > 0 and pwd_loc.count() > 0 and email_loc.is_visible() and pwd_loc.is_visible():
                            email_loc.fill(acc["email"])
                            pwd_loc.fill(acc["password"])
                            filled = True
                            with self._lock:
                                acc["status_detail"] = "Đã điền email & mật khẩu — hãy hoàn tất Cloudflare Turnstile và bấm Đăng nhập trên trình duyệt"
                            self._log("INFO", f"[{acc['email']}] Đã tự điền form. Chờ người dùng hoàn tất Turnstile & Đăng nhập...")
                    except Exception:
                        pass

                # Check cookies for aivoice_refresh_token (throttled to ~1s or immediately once AT is captured)
                now_t = time.time()
                if captured["access_token"] or (now_t - last_cookie_check >= 1.0):
                    last_cookie_check = now_t
                    try:
                        for ck in context.cookies():
                            if ck.get("name") == "aivoice_refresh_token" and ck.get("value"):
                                captured["refresh_token"] = clean_token(ck["value"])
                    except Exception:
                        pass

                # Stop waiting once we have both AT & RT, or 3s after AT arrived
                if captured["access_token"] and captured["refresh_token"]:
                    break
                if captured["access_token"] and at_captured_at and (now_t - at_captured_at[0] >= 3.0):
                    break

                # Use Playwright wait_for_timeout instead of time.sleep so the browser event loop stays responsive
                try:
                    page.wait_for_timeout(200)
                except Exception:
                    break
        finally:
            # Close ephemeral context WITHOUT clicking logout so refresh_token stays valid!
            try:
                context.close()
            except Exception:
                pass

        return captured

    def _run_loop(
        self,
        target_ids: List[str],
        collector_fn: Optional[Callable[[Dict[str, Any]], Dict[str, str]]] = None,
    ) -> None:
        pw_ctx = None
        browser = None
        try:
            if collector_fn is None:
                try:
                    from playwright.sync_api import sync_playwright  # type: ignore
                except ImportError as exc:
                    self._log(
                        "ERROR",
                        "Chưa cài thư viện 'playwright' trong Python. Hãy chạy: pip install -r requirements-harvester.txt",
                    )
                    raise RuntimeError(
                        "Chưa cài playwright. Chạy: pip install -r requirements-harvester.txt"
                    ) from exc
                pw_ctx = sync_playwright().start()
                browser = self._launch_playwright_browser(pw_ctx)
                self._log("INFO", "Đã mở trình duyệt thu thập bán tự động (mỗi tài khoản 1 phiên ẩn danh tách biệt).")

            for aid in target_ids:
                if self._stop_event.is_set():
                    break
                self._skip_event.clear()

                with self._lock:
                    acc = next((a for a in self._accounts if a["id"] == aid), None)
                    if not acc:
                        continue
                    self._active_id = aid
                    acc["status"] = "running"
                    acc["status_detail"] = "Đang mở trang đăng nhập Vbee..."

                try:
                    if collector_fn is not None:
                        res = collector_fn(acc)
                    else:
                        res = self._harvest_one_with_playwright(browser, acc)

                    if self._stop_event.is_set() and not res.get("access_token"):
                        with self._lock:
                            acc["status"] = "pending"
                            acc["status_detail"] = "Đã dừng bởi người dùng"
                        break
                    if self._skip_event.is_set() and not res.get("access_token"):
                        with self._lock:
                            acc["status"] = "skipped"
                            acc["status_detail"] = "Đã bỏ qua"
                        self._log("WARNING", f"Đã bỏ qua tài khoản {acc['email']}.")
                        continue

                    if res.get("access_token"):
                        self.record_captured_tokens(
                            aid,
                            access_token=res.get("access_token", ""),
                            refresh_token=res.get("refresh_token", ""),
                        )
                    else:
                        with self._lock:
                            acc["status"] = "failed"
                            acc["status_detail"] = "Chưa bắt được access_token (hết thời gian chờ hoặc đã đóng cửa sổ)"
                        self._log("WARNING", f"[{acc['email']}] Chưa bắt được token.")
                except Exception as exc:
                    with self._lock:
                        acc["status"] = "failed"
                        acc["status_detail"] = f"Lỗi: {exc}"
                    self._log("ERROR", f"[{acc['email']}] Lỗi khi thu thập: {exc}")
        except Exception as exc:
            self._log("ERROR", str(exc))
        finally:
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass
            if pw_ctx is not None:
                try:
                    pw_ctx.stop()
                except Exception:
                    pass
            with self._lock:
                self._running = False
                self._active_id = None
            self._log("INFO", "Phiên thu thập đã kết thúc.")
