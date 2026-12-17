import json
import logging
import queue
import threading
import time
from collections import deque
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Deque, Dict, Generator, List, Optional

from backend.utils.security import redact_dict, redact_text

# Custom SUCCESS level between INFO (20) and WARNING (30)
SUCCESS_LEVEL = 25
logging.addLevelName(SUCCESS_LEVEL, "SUCCESS")


class SecretRedactionFilter(logging.Filter):
    """Automatically redact sensitive tokens/headers/cookies from every log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_text(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = redact_dict(record.args)
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    redact_text(a) if isinstance(a, str) else a for a in record.args
                )
        return True


class LoggerService:
    """
    Unified logging + live console event bus:
    - Rotating app.log & error.log (text format + secret redaction)
    - Optional app.jsonl for structured log inspection
    - In-memory ring buffers + SSE broadcast for 4 channels: app, http, queue, auth
    """

    def __init__(self, logs_dir: Path, max_bytes: int = 5 * 1024 * 1024, backup_count: int = 5):
        self.logs_dir = logs_dir
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.app_log_path = self.logs_dir / "app.log"
        self.error_log_path = self.logs_dir / "error.log"
        self.jsonl_log_path = self.logs_dir / "app.jsonl"

        self._lock = threading.RLock()
        self._event_id = 0
        self._buffers: Dict[str, Deque[Dict[str, Any]]] = {
            "app": deque(maxlen=600),
            "http": deque(maxlen=300),
            "queue": deque(maxlen=300),
            "auth": deque(maxlen=250),
        }
        self._subscribers: List[queue.Queue] = []

        self._logger = logging.getLogger(f"vbee_tts_tool_{id(self)}")
        self._logger.setLevel(logging.DEBUG)
        self._logger.propagate = False
        self._logger.handlers.clear()

        redaction_filter = SecretRedactionFilter()
        formatter = logging.Formatter(
            "[%(asctime)s] [%(levelname)s] [%(module_tag)s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

        app_handler = RotatingFileHandler(
            self.app_log_path,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        app_handler.setLevel(logging.DEBUG)
        app_handler.setFormatter(formatter)
        app_handler.addFilter(redaction_filter)
        self._logger.addHandler(app_handler)

        error_handler = RotatingFileHandler(
            self.error_log_path,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        error_handler.setLevel(logging.ERROR)
        error_handler.setFormatter(formatter)
        error_handler.addFilter(redaction_filter)
        self._logger.addHandler(error_handler)

    def _next_id(self) -> int:
        with self._lock:
            self._event_id += 1
            return self._event_id

    def _publish(self, channel: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        event = {
            "id": self._next_id(),
            "channel": channel,
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "ts_epoch": time.time(),
            **redact_dict(payload),
        }
        with self._lock:
            if channel in self._buffers:
                self._buffers[channel].append(event)
            dead: List[queue.Queue] = []
            for sub in self._subscribers:
                try:
                    sub.put_nowait(event)
                except queue.Full:
                    dead.append(sub)
            for d in dead:
                if d in self._subscribers:
                    self._subscribers.remove(d)
        return event

    def _append_jsonl(self, record: Dict[str, Any]) -> None:
        try:
            if self.jsonl_log_path.exists() and self.jsonl_log_path.stat().st_size > 5 * 1024 * 1024:
                backup = self.logs_dir / "app.jsonl.1"
                if backup.exists():
                    backup.unlink(missing_ok=True)
                self.jsonl_log_path.rename(backup)
            with open(self.jsonl_log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def log(
        self,
        level: str,
        module: str,
        message: str,
        job_id: Optional[str] = None,
        extra: Optional[Dict[str, Any]] = None,
        exc_info: bool = False,
    ) -> Dict[str, Any]:
        lvl = level.upper()
        tag = f"{module}/{job_id}" if job_id else module
        safe_msg = redact_text(str(message))
        numeric = {
            "DEBUG": logging.DEBUG,
            "INFO": logging.INFO,
            "SUCCESS": SUCCESS_LEVEL,
            "WARNING": logging.WARNING,
            "ERROR": logging.ERROR,
        }.get(lvl, logging.INFO)

        self._logger.log(
            numeric,
            safe_msg,
            extra={"module_tag": tag},
            exc_info=exc_info,
        )

        event = self._publish(
            "app",
            {
                "level": lvl,
                "module": module,
                "job_id": job_id,
                "tag": tag,
                "message": safe_msg,
                "extra": redact_dict(extra) if extra else None,
            },
        )
        self._append_jsonl(event)
        return event

    def debug(self, module: str, message: str, job_id: Optional[str] = None, extra: Optional[Dict[str, Any]] = None):
        return self.log("DEBUG", module, message, job_id=job_id, extra=extra)

    def info(self, module: str, message: str, job_id: Optional[str] = None, extra: Optional[Dict[str, Any]] = None):
        return self.log("INFO", module, message, job_id=job_id, extra=extra)

    def success(self, module: str, message: str, job_id: Optional[str] = None, extra: Optional[Dict[str, Any]] = None):
        return self.log("SUCCESS", module, message, job_id=job_id, extra=extra)

    def warning(self, module: str, message: str, job_id: Optional[str] = None, extra: Optional[Dict[str, Any]] = None):
        return self.log("WARNING", module, message, job_id=job_id, extra=extra)

    def error(
        self,
        module: str,
        message: str,
        job_id: Optional[str] = None,
        extra: Optional[Dict[str, Any]] = None,
        exc_info: bool = False,
    ):
        return self.log("ERROR", module, message, job_id=job_id, extra=extra, exc_info=exc_info)

    def log_http(
        self,
        method: str,
        endpoint: str,
        status_code: Optional[int],
        duration_ms: float,
        request_payload: Any = None,
        response_body: Any = None,
        headers: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
        job_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Record masked API/HTTP inspector event."""
        return self._publish(
            "http",
            {
                "method": method.upper(),
                "endpoint": endpoint,
                "status_code": status_code,
                "duration_ms": round(duration_ms, 1),
                "request_payload": redact_dict(request_payload),
                "response_body": redact_dict(response_body),
                "headers": redact_dict(headers) if headers else None,
                "error": redact_text(error) if error else None,
                "job_id": job_id,
            },
        )

    def log_queue_event(self, action: str, message: str, job_id: Optional[str] = None, stats: Optional[Dict[str, Any]] = None):
        return self._publish(
            "queue",
            {
                "action": action,
                "message": redact_text(message),
                "job_id": job_id,
                "stats": stats or {},
            },
        )

    def log_auth_event(self, event_type: str, level: str, message: str, profile_id: Optional[str] = None, details: Optional[Dict[str, Any]] = None):
        self.log(level, "Auth", message)
        return self._publish(
            "auth",
            {
                "event_type": event_type,
                "level": level.upper(),
                "message": redact_text(message),
                "profile_id": profile_id,
                "details": redact_dict(details) if details else {},
            },
        )

    def get_snapshot(self) -> Dict[str, List[Dict[str, Any]]]:
        with self._lock:
            return {k: list(v) for k, v in self._buffers.items()}

    def subscribe_sse(self) -> Generator[str, None, None]:
        """Yield Server-Sent Events lines for real-time console streaming."""
        q: queue.Queue = queue.Queue(maxsize=300)
        with self._lock:
            self._subscribers.append(q)
        try:
            yield f"event: connected\ndata: {json.dumps({'status': 'ok'})}\n\n"
            while True:
                try:
                    event = q.get(timeout=15.0)
                    yield f"event: {event['channel']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
                except queue.Empty:
                    yield ": keepalive\n\n"
        finally:
            with self._lock:
                if q in self._subscribers:
                    self._subscribers.remove(q)

    def close(self) -> None:
        for h in list(self._logger.handlers):
            h.close()
            self._logger.removeHandler(h)
