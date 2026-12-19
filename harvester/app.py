import json
from datetime import datetime
from pathlib import Path
from typing import Optional

from flask import Flask, Response, jsonify, render_template, request

from harvester.collector import HarvesterSessionManager


def create_harvester_app(temp_dir: Optional[Path] = None) -> Flask:
    base = Path(__file__).resolve().parent
    app = Flask(
        __name__,
        template_folder=str(base / "templates"),
        static_folder=str(base / "static"),
        static_url_path="/static",
    )
    app.config["JSON_AS_ASCII"] = False
    manager = HarvesterSessionManager(temp_dir=temp_dir)
    app.extensions["harvester"] = manager

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/state")
    def get_state():
        return jsonify({"ok": True, "data": manager.get_state()})

    @app.post("/api/accounts/load")
    def load_accounts():
        body = request.get_json(silent=True) or {}
        raw_text = str(body.get("text") or "")
        append = bool(body.get("append", False))
        res = manager.load_accounts(raw_text, append=append)
        return jsonify({"ok": True, "message": f"Đã nạp {res['added']} tài khoản", "data": res})

    @app.post("/api/session/start")
    def start_session():
        body = request.get_json(silent=True) or {}
        ids = body.get("account_ids")
        channel = str(body.get("browser_channel") or "auto")
        res = manager.start(account_ids=ids if isinstance(ids, list) else None, browser_channel=channel)
        return jsonify({"ok": True, "message": f"Bắt đầu thu thập {res['queued']} tài khoản", "data": res})

    @app.post("/api/session/skip")
    def skip_current():
        manager.skip_current()
        return jsonify({"ok": True, "message": "Đã chuyển sang tài khoản tiếp theo"})

    @app.post("/api/session/stop")
    def stop_session():
        manager.stop()
        return jsonify({"ok": True, "message": "Đã gửi lệnh dừng phiên thu thập"})

    @app.post("/api/export/single/<account_id>")
    def export_single(account_id: str):
        pkg = manager.export_single(account_id)
        return jsonify({"ok": True, "data": pkg})

    @app.post("/api/export/batch")
    def export_batch():
        body = request.get_json(silent=True) or {}
        include_at_only = bool(body.get("include_at_only", False))
        pkg = manager.export_batch(include_at_only=include_at_only)
        return jsonify({"ok": True, "data": pkg})

    @app.get("/api/export/download")
    def download_batch():
        include_at_only = request.args.get("include_at_only", "0").lower() in ("1", "true", "yes")
        pkg = manager.export_batch(include_at_only=include_at_only)
        fname = f"vbee_tokens_export_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        return Response(
            json.dumps(pkg, ensure_ascii=False, indent=2),
            mimetype="application/json; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename={fname}"},
        )

    @app.post("/api/session/wipe")
    def wipe_session():
        res = manager.wipe_session()
        return jsonify(
            {
                "ok": True,
                "message": f"Đã xóa sạch {res['cleared_accounts']} tài khoản trong RAM và {res['removed_temp_items']} mục tạm.",
                "data": res,
            }
        )

    @app.errorhandler(ValueError)
    def handle_val_err(exc: ValueError):
        return jsonify({"ok": False, "error": str(exc)}), 400

    @app.errorhandler(Exception)
    def handle_exc(exc: Exception):
        return jsonify({"ok": False, "error": str(exc)}), 500

    return app
