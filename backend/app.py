import sys
from pathlib import Path
from typing import Optional

from flask import Flask, jsonify, render_template
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

from backend.config_manager import ConfigManager, get_base_dir
from backend.routes import api_auth, api_history, api_system, api_tts
from backend.services.auth_token import AuthError, AuthTokenManager
from backend.services.db import Database
from backend.services.logger_service import LoggerService
from backend.services.tts_queue import TTSQueueService
from backend.services.vbee_client import VbeeAPIError, VbeeClient


def _get_frontend_dirs(base_dir: Path) -> tuple[Path, Path]:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        meipass = Path(sys._MEIPASS)
        return meipass / "frontend" / "templates", meipass / "frontend" / "static"
    if (base_dir / "frontend" / "templates").exists():
        return base_dir / "frontend" / "templates", base_dir / "frontend" / "static"
    pkg_root = get_base_dir()
    return pkg_root / "frontend" / "templates", pkg_root / "frontend" / "static"


def create_app(base_dir: Optional[Path] = None, start_worker: bool = True) -> Flask:
    root = base_dir or get_base_dir()
    templates_dir, static_dir = _get_frontend_dirs(root)

    app = Flask(
        __name__,
        template_folder=str(templates_dir),
        static_folder=str(static_dir),
        static_url_path="/static",
    )
    app.config["JSON_AS_ASCII"] = False
    app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024  # 20MB upload limit
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

    config = ConfigManager(base_dir=root)
    logger = LoggerService(
        logs_dir=config.logs_dir,
        max_bytes=int(config.get("maintenance", "log_max_bytes", 5242880)),
        backup_count=int(config.get("maintenance", "log_backup_count", 5)),
    )
    db = Database(db_path=config.data_dir / "vbee_tts.db")
    db.seed_default_presets(config.get_voices_data().get("default_presets", []))

    auth = AuthTokenManager(tokens_path=config.data_dir / "tokens.json", config=config, logger=logger)
    if start_worker:
        auth.start_background_refresher(interval_seconds=300)
    vbee_client = VbeeClient(auth_manager=auth, config=config, logger=logger)
    queue_svc = TTSQueueService(
        db=db,
        vbee_client=vbee_client,
        config=config,
        logger=logger,
        auto_start=start_worker,
    )

    app.extensions["vbee_services"] = {
        "config": config,
        "logger": logger,
        "db": db,
        "auth": auth,
        "client": vbee_client,
        "queue": queue_svc,
    }

    # Register blueprints
    app.register_blueprint(api_auth.bp)
    app.register_blueprint(api_tts.bp)
    app.register_blueprint(api_history.bp)
    app.register_blueprint(api_system.bp)

    @app.context_processor
    def inject_asset_version():
        # Cache-bust static JS/CSS automatically whenever files are updated on VPS
        try:
            mtimes = [
                int(p.stat().st_mtime)
                for p in (static_dir / "js" / "app.js", static_dir / "css" / "style.css")
                if p.exists()
            ]
            ver = str(max(mtimes)) if mtimes else "1"
        except Exception:
            ver = "1"
        return {"asset_ver": ver}

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/favicon.ico")
    def favicon():
        return app.send_static_file("img/favicon.ico")

    @app.get("/health")
    def health():
        return jsonify({"ok": True, "status": "healthy"})

    # Global exception handlers
    @app.errorhandler(ValueError)
    def handle_value_error(exc: ValueError):
        logger.warning("Validation", str(exc))
        return jsonify({"ok": False, "error": str(exc)}), 400

    @app.errorhandler(AuthError)
    def handle_auth_error(exc: AuthError):
        logger.warning("Auth", str(exc))
        return jsonify({"ok": False, "error": str(exc), "code": "AUTH_ERROR"}), 401

    @app.errorhandler(VbeeAPIError)
    def handle_vbee_error(exc: VbeeAPIError):
        logger.error("VbeeAPI", str(exc))
        return jsonify({"ok": False, "error": str(exc), "code": "VBEE_API_ERROR"}), 502

    @app.errorhandler(HTTPException)
    def handle_http_exc(exc: HTTPException):
        return jsonify({"ok": False, "error": exc.description or "Yêu cầu không hợp lệ"}), exc.code or 500

    @app.errorhandler(Exception)
    def handle_unexpected(exc: Exception):
        logger.error("Server", f"Lỗi hệ thống không mong muốn: {exc}", exc_info=True)
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "Đã xảy ra lỗi hệ thống nội bộ. Vui lòng xem chi tiết trong mục Nhật ký / error.log.",
                    "technical_detail": str(exc),
                }
            ),
            500,
        )

    logger.info("Server", "Khởi tạo ứng dụng Vbee TTS Tool thành công")
    return app
