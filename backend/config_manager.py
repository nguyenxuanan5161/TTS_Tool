import copy
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any, Dict

from backend.utils.security import atomic_write_json


def get_base_dir() -> Path:
    """Return project root directory (compatible with PyInstaller frozen builds)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    result = copy.deepcopy(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], val)
        else:
            result[key] = copy.deepcopy(val)
    return result


class ConfigManager:
    """Thread-safe application configuration manager with defaults, persistence, and export/import."""

    def __init__(self, base_dir: Path | None = None):
        self.base_dir = base_dir or get_base_dir()
        self.config_dir = self.base_dir / "config"
        self.data_dir = self.base_dir / "data"
        self.logs_dir = self.base_dir / "logs"
        self.temp_dir = self.base_dir / "temp"

        self.default_config_path = self.config_dir / "default_config.json"
        self.user_config_path = self.data_dir / "user_config.json"
        self.voices_path = self.config_dir / "voices.json"

        self._lock = threading.RLock()
        self._config: Dict[str, Any] = {}
        self._ensure_dirs()
        self.reload()

    def _ensure_dirs(self) -> None:
        for d in (self.config_dir, self.data_dir, self.logs_dir, self.temp_dir):
            d.mkdir(parents=True, exist_ok=True)

    def _load_defaults(self) -> Dict[str, Any]:
        if self.default_config_path.exists():
            with open(self.default_config_path, "r", encoding="utf-8") as f:
                return json.load(f)
        return {
            "server": {"host": "127.0.0.1", "port": 5055, "auto_open_browser": True},
            "tts": {
                "default_voice": "hn_female_ngochuyen_full_48k-fhg",
                "default_speed": 1.0,
                "default_audio_type": "mp3",
                "default_bitrate": 128,
                "client_pause": {
                    "sentenceBreak": 0.45,
                    "mediumBreak": 0.25,
                    "majorBreak": 0.3,
                    "paragraphBreak": 0.6,
                },
                "max_chunk_chars": 3000,
                "auto_merge_chunks": True,
                "normalize_text": True,
                "apply_dictionary": True,
            },
            "watermark": {
                "enabled": True,
                "engine": "auto",
                "scan_mode": "full",
                "padding_ms": 80,
                "silence_db": -32,
                "min_silence_sec": 0.25,
                "keywords": [
                    "vb chấm vn",
                    "vbee",
                    "v bee",
                    "công nghệ ai",
                    "trí tuệ nhân tạo",
                    "tổng hợp từ",
                    "truyện được tải",
                    "full.vn",
                    "ngọc huyền",
                    "phú hòa",
                    "mạnh dũng",
                    "tạch tù spích",
                    "tách tù spích",
                    "tex tu bít",
                    "giọng đọc nhân tạo",
                    "trải nghiệm công nghệ",
                    "bản quyền thuộc về",
                    "vb",
                    "vn",
                    "Giọng đọc được tạo bởi",
                    "VB-TRIM-VN",
                    "vB-VN",
                    "vB-Trim",
                    "được tạo bởi vB",
                    "Vbee",
                    "bản quyền",
                    "liên hệ studio",
                    "vB",
                    "Vb",
                ],
            },
            "queue": {
                "initial_wait_seconds": 10.0,
                "poll_interval_seconds": 2.0,
                "max_poll_attempts": 30,
                "fallback_list_attempts": 10,
                "request_timeout_seconds": 20,
                "download_timeout_seconds": 45,
                "delay_between_requests": 2.0,
                "max_retries": 3,
                "retry_base_delay": 2.0,
            },
            "auth": {
                "auto_refresh_margin_seconds": 3600,
                "max_401_retries": 1,
                "default_refresh_payload": {"clientId": "aivoice-web-application"},
                "auto_switch_account": True,
                "adaptive_chunking_by_quota": True,
                "default_account_quota": 3000,
            },
            "output": {
                "directory": "output",
                "naming_pattern": "{date}_{index}_{slug}",
                "prefix": "vbee",
                "conflict_policy": "increment",
            },
            "maintenance": {
                "log_max_bytes": 5242880,
                "log_backup_count": 5,
                "log_retention_days": 14,
                "history_retention_days": 90,
                "ffmpeg_path": "",
            },
        }

    def reload(self) -> Dict[str, Any]:
        with self._lock:
            defaults = self._load_defaults()
            user_cfg: Dict[str, Any] = {}
            if self.user_config_path.exists():
                try:
                    with open(self.user_config_path, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                        if isinstance(loaded, dict):
                            user_cfg = loaded
                except Exception:
                    user_cfg = {}
            merged = _deep_merge(defaults, user_cfg)
            # Apply optional env overrides
            if os.getenv("VBEE_HOST"):
                merged["server"]["host"] = os.getenv("VBEE_HOST")
            if os.getenv("VBEE_PORT"):
                try:
                    merged["server"]["port"] = int(os.getenv("VBEE_PORT", "5055"))
                except ValueError:
                    pass
            if os.getenv("FFMPEG_PATH"):
                merged["maintenance"]["ffmpeg_path"] = os.getenv("FFMPEG_PATH")
            self._config = merged
            self.get_output_dir().mkdir(parents=True, exist_ok=True)
            return copy.deepcopy(self._config)

    def get_all(self) -> Dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._config)

    def get(self, section: str, key: str, default: Any = None) -> Any:
        with self._lock:
            return copy.deepcopy(self._config.get(section, {}).get(key, default))

    def update(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(patch, dict):
            raise ValueError("Dữ liệu cấu hình phải là đối tượng JSON")
        with self._lock:
            updated = _deep_merge(self._config, patch)
            # Basic validation
            tts = updated.get("tts", {})
            tts["max_chunk_chars"] = max(100, min(10000, int(tts.get("max_chunk_chars", 3000))))
            tts["default_speed"] = max(0.5, min(2.0, float(tts.get("default_speed", 1.0))))
            wm = updated.get("watermark", {})
            if isinstance(wm, dict):
                wm["enabled"] = bool(wm.get("enabled", True))
                wm["padding_ms"] = max(0, min(1000, int(wm.get("padding_ms", 80))))
                if isinstance(wm.get("keywords"), list):
                    wm["keywords"] = [str(k).strip() for k in wm["keywords"] if str(k).strip()]
            auth_cfg = updated.get("auth", {})
            if isinstance(auth_cfg, dict):
                auth_cfg["auto_switch_account"] = bool(auth_cfg.get("auto_switch_account", True))
                auth_cfg["adaptive_chunking_by_quota"] = bool(auth_cfg.get("adaptive_chunking_by_quota", True))
                auth_cfg["default_account_quota"] = max(100, min(10000000, int(auth_cfg.get("default_account_quota", 3000))))
            q = updated.get("queue", {})
            q["initial_wait_seconds"] = max(0.0, min(60.0, float(q.get("initial_wait_seconds", 10.0))))
            q["poll_interval_seconds"] = max(0.5, min(30.0, float(q.get("poll_interval_seconds", 2.0))))
            q["max_poll_attempts"] = max(1, min(300, int(q.get("max_poll_attempts", 30))))
            q["request_timeout_seconds"] = max(5, min(120, int(q.get("request_timeout_seconds", 20))))
            q["delay_between_requests"] = max(0.0, min(60.0, float(q.get("delay_between_requests", 2.0))))
            q["max_retries"] = max(0, min(10, int(q.get("max_retries", 3))))

            self._config = updated
            atomic_write_json(self.user_config_path, self._config)
            self.get_output_dir().mkdir(parents=True, exist_ok=True)
            return copy.deepcopy(self._config)

    def get_output_dir(self) -> Path:
        raw_dir = self.get("output", "directory", "output") or "output"
        p = Path(raw_dir)
        if not p.is_absolute():
            p = (self.base_dir / p).resolve()
        return p

    def get_voices_data(self) -> Dict[str, Any]:
        if self.voices_path.exists():
            try:
                with open(self.voices_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {
            "voices": [
                {
                    "code": "hn_female_ngochuyen_full_48k-fhg",
                    "name": "Ngọc Huyền (Nữ Hà Nội)",
                    "region": "Bắc",
                    "gender": "Nữ",
                }
            ],
            "default_presets": [],
        }
