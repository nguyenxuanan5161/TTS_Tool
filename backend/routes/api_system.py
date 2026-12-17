import json
import platform
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

from flask import Blueprint, Response, current_app, jsonify, request, send_file, stream_with_context

from backend.services.audio_merger import AudioMerger
from backend.utils.security import redact_text, safe_resolve_under

bp = Blueprint("api_system", __name__, url_prefix="/api")

ALLOWED_DIAG_COMMANDS = {
    "help": "Hiển thị danh sách lệnh chẩn đoán an toàn được hỗ trợ",
    "status": "Xem trạng thái server, hàng đợi, ffmpeg và token hiện tại",
    "check-token": "Giải mã cục bộ hạn sử dụng JWT access_token và refresh_token",
    "refresh": "Chủ động làm mới access_token qua Keycloak refresh-token",
    "test-api": "Gọi thử API Vbee để kiểm tra kết nối thực tế",
    "stats": "Thống kê ký tự đã xử lý, số tác vụ và dung lượng thư mục",
    "clear-temp": "Dọn dẹp toàn bộ file trung gian trong thư mục temp/",
    "export-diag": "Xuất báo cáo chẩn đoán nhanh (đã che toàn bộ token nhạy cảm)",
}


def _svcs():
    return current_app.extensions["vbee_services"]


def _collect_cleanup_targets(temp_dir: Path) -> Dict[str, Any]:
    files: List[Path] = []
    if temp_dir.exists():
        for p in temp_dir.rglob("*"):
            if p.is_file() and p.name != ".gitkeep":
                files.append(p)
    total_bytes = sum(f.stat().st_size for f in files if f.exists())
    return {"file_count": len(files), "total_bytes": total_bytes, "files": files}


# --- Settings ---
@bp.get("/settings")
def get_settings():
    cfg = _svcs()["config"]
    ffmpeg_info = AudioMerger(cfg.get("maintenance", "ffmpeg_path", "")).get_status()
    return jsonify({"ok": True, "data": cfg.get_all(), "ffmpeg": ffmpeg_info})


@bp.put("/settings")
def update_settings():
    body = request.get_json(silent=True) or {}
    updated = _svcs()["config"].update(body)
    _svcs()["logger"].info("Settings", "Đã cập nhật cấu hình hệ thống")
    return jsonify({"ok": True, "message": "Đã lưu cài đặt thành công", "data": updated})


@bp.get("/settings/export")
def export_settings():
    cfg = _svcs()["config"].get_all()
    return Response(
        json.dumps(cfg, ensure_ascii=False, indent=2),
        mimetype="application/json; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=vbee_tts_settings.json"},
    )


@bp.post("/settings/import")
def import_settings():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"ok": False, "error": "File cấu hình JSON không hợp lệ"}), 400
    updated = _svcs()["config"].update(body)
    _svcs()["logger"].info("Settings", "Đã khôi phục cấu hình từ bản sao lưu JSON")
    return jsonify({"ok": True, "message": "Đã khôi phục cấu hình thành công", "data": updated})


# --- Cleanup ---
@bp.get("/system/cleanup-preview")
def cleanup_preview():
    svcs = _svcs()
    temp_info = _collect_cleanup_targets(svcs["config"].temp_dir)
    failed_jobs = svcs["db"].list_jobs(statuses=["failed", "cancelled"], limit=500)
    return jsonify(
        {
            "ok": True,
            "data": {
                "temp_file_count": temp_info["file_count"],
                "temp_bytes": temp_info["total_bytes"],
                "failed_job_count": len(failed_jobs),
            },
        }
    )


@bp.post("/system/cleanup")
def cleanup_execute():
    svcs = _svcs()
    body = request.get_json(silent=True) or {}
    clear_temp = bool(body.get("clear_temp", True))
    clear_failed = bool(body.get("clear_failed_jobs", False))

    freed_bytes = 0
    removed_files = 0
    removed_jobs = 0

    if clear_temp:
        temp_dir = svcs["config"].temp_dir
        info = _collect_cleanup_targets(temp_dir)
        freed_bytes = info["total_bytes"]
        removed_files = info["file_count"]
        if temp_dir.exists():
            for child in temp_dir.iterdir():
                if child.name == ".gitkeep":
                    continue
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)

    if clear_failed:
        failed_jobs = svcs["db"].list_jobs(statuses=["failed", "cancelled"], limit=1000)
        removed_jobs = svcs["db"].delete_jobs_bulk([j["id"] for j in failed_jobs])

    svcs["logger"].info(
        "System",
        f"Dọn dẹp hệ thống hoàn tất: xóa {removed_files} file tạm ({freed_bytes} bytes), {removed_jobs} job lỗi/hủy",
    )
    return jsonify(
        {
            "ok": True,
            "message": "Đã dọn dẹp hệ thống thành công",
            "data": {
                "removed_files": removed_files,
                "freed_bytes": freed_bytes,
                "removed_jobs": removed_jobs,
            },
        }
    )


# --- Persistent Logs Management ---
@bp.get("/logs")
def list_log_files():
    logs_dir = _svcs()["config"].logs_dir
    files = []
    if logs_dir.exists():
        for p in sorted(logs_dir.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
            if p.is_file() and p.name != ".gitkeep":
                st = p.stat()
                files.append(
                    {
                        "name": p.name,
                        "size_bytes": st.st_size,
                        "modified_at": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                    }
                )
    return jsonify({"ok": True, "data": files})


@bp.get("/logs/<path:filename>")
def read_log_file(filename: str):
    logs_dir = _svcs()["config"].logs_dir
    target = safe_resolve_under(logs_dir, filename)
    if not target.exists() or not target.is_file():
        return jsonify({"ok": False, "error": "Không tìm thấy file log"}), 404

    keyword = request.args.get("search", "").strip().lower()
    level = request.args.get("level", "").strip().upper()
    tail = min(2000, max(50, int(request.args.get("tail", 500))))

    with open(target, "r", encoding="utf-8", errors="replace") as f:
        lines = f.readlines()

    filtered = []
    for ln in lines:
        if level and f"[{level}]" not in ln.upper():
            continue
        if keyword and keyword not in ln.lower():
            continue
        filtered.append(redact_text(ln.rstrip("\r\n")))

    total_matched = len(filtered)
    sliced = filtered[-tail:]
    return jsonify(
        {
            "ok": True,
            "data": {
                "name": target.name,
                "total_lines": len(lines),
                "matched_lines": total_matched,
                "lines": sliced,
            },
        }
    )


@bp.get("/logs/<path:filename>/download")
def download_log_file(filename: str):
    logs_dir = _svcs()["config"].logs_dir
    target = safe_resolve_under(logs_dir, filename)
    if not target.exists() or not target.is_file():
        return jsonify({"ok": False, "error": "Không tìm thấy file log"}), 404
    return send_file(target, as_attachment=True, download_name=target.name)


@bp.delete("/logs/<path:filename>")
def delete_log_file(filename: str):
    logs_dir = _svcs()["config"].logs_dir
    target = safe_resolve_under(logs_dir, filename)
    if not target.exists() or not target.is_file():
        return jsonify({"ok": False, "error": "Không tìm thấy file log"}), 404
    # If active app.log or error.log, truncate cleanly instead of failing on Windows file lock
    if target.name in ("app.log", "error.log", "app.jsonl"):
        with open(target, "w", encoding="utf-8") as f:
            f.write("")
        msg = f"Đã làm trống file log đang hoạt động '{target.name}'"
    else:
        target.unlink()
        msg = f"Đã xóa file log '{target.name}'"
    _svcs()["logger"].info("Logs", msg)
    return jsonify({"ok": True, "message": msg})


# --- Live Console SSE & Snapshot ---
@bp.get("/console/snapshot")
def console_snapshot():
    svcs = _svcs()
    return jsonify(
        {
            "ok": True,
            "data": {
                "channels": svcs["logger"].get_snapshot(),
                "monitor": svcs["queue"].get_monitor_state(),
                "auth": svcs["auth"].get_status(),
            },
        }
    )


@bp.get("/console/stream")
def console_stream():
    logger_svc = _svcs()["logger"]
    return Response(
        stream_with_context(logger_svc.subscribe_sse()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


# --- Quick Diagnostics Console (Strict Whitelist) ---
@bp.post("/console/exec")
def console_exec():
    svcs = _svcs()
    body = request.get_json(silent=True) or {}
    raw_cmd = (body.get("command") or "").strip().lower()
    if not raw_cmd:
        return jsonify({"ok": False, "error": "Vui lòng nhập lệnh (gõ 'help' để xem danh sách)"}), 400

    cmd = raw_cmd.split()[0]
    if cmd not in ALLOWED_DIAG_COMMANDS:
        return jsonify(
            {
                "ok": False,
                "error": f"Lệnh '{cmd}' không nằm trong danh sách chẩn đoán an toàn. Gõ 'help' để xem các lệnh hợp lệ.",
            }
        ), 400

    if cmd == "help":
        lines = [f"  {k:<14} - {v}" for k, v in ALLOWED_DIAG_COMMANDS.items()]
        return jsonify({"ok": True, "data": {"command": cmd, "output": "Các lệnh chẩn đoán hợp lệ:\n" + "\n".join(lines)}})

    if cmd == "status":
        auth = svcs["auth"].get_status()
        mon = svcs["queue"].get_monitor_state()
        ffmpeg = AudioMerger(svcs["config"].get("maintenance", "ffmpeg_path", "")).get_status()
        out = {
            "python": sys.version.split()[0],
            "os": platform.platform(),
            "worker_state": mon["worker_state"],
            "global_paused": mon["global_paused"],
            "active_job_id": mon["active_job_id"],
            "ffmpeg_available": ffmpeg["available"],
            "profile": auth["profile_name"],
            "token_state": auth["connection_label"],
        }
        return jsonify({"ok": True, "data": {"command": cmd, "output": json.dumps(out, ensure_ascii=False, indent=2)}})

    if cmd == "check-token":
        auth = svcs["auth"].get_status()
        summary = {
            "profile": auth["profile_name"],
            "connection_state": auth["connection_state"],
            "access_token": auth["access_info"],
            "refresh_token": auth["refresh_info"],
        }
        return jsonify({"ok": True, "data": {"command": cmd, "output": json.dumps(summary, ensure_ascii=False, indent=2)}})

    if cmd == "refresh":
        svcs["auth"].refresh_access_token(force=True)
        auth = svcs["auth"].get_status()
        return jsonify(
            {
                "ok": True,
                "data": {
                    "command": cmd,
                    "output": f"Gia hạn thành công! Hạn còn lại access_token: {auth['access_info'].get('remaining_seconds')} giây.",
                },
            }
        )

    if cmd == "test-api":
        res = svcs["auth"].test_connection()
        return jsonify({"ok": True, "data": {"command": cmd, "output": json.dumps(res, ensure_ascii=False, indent=2)}})

    if cmd == "stats":
        st = svcs["db"].get_stats()
        return jsonify({"ok": True, "data": {"command": cmd, "output": json.dumps(st, ensure_ascii=False, indent=2)}})

    if cmd == "clear-temp":
        temp_dir = svcs["config"].temp_dir
        info = _collect_cleanup_targets(temp_dir)
        if temp_dir.exists():
            for child in temp_dir.iterdir():
                if child.name == ".gitkeep":
                    continue
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
        return jsonify(
            {
                "ok": True,
                "data": {
                    "command": cmd,
                    "output": f"Đã xóa {info['file_count']} file tạm (giải phóng {info['total_bytes']} bytes).",
                },
            }
        )

    if cmd == "export-diag":
        diag = {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "python": sys.version,
            "platform": platform.platform(),
            "auth": svcs["auth"].get_status(),
            "queue_monitor": svcs["queue"].get_monitor_state(),
            "stats": svcs["db"].get_stats(),
            "ffmpeg": AudioMerger(svcs["config"].get("maintenance", "ffmpeg_path", "")).get_status(),
            "recent_errors": [e for e in svcs["logger"].get_snapshot().get("app", []) if e.get("level") == "ERROR"][-10:],
        }
        return jsonify({"ok": True, "data": {"command": cmd, "output": json.dumps(diag, ensure_ascii=False, indent=2)}})

    return jsonify({"ok": False, "error": "Lệnh không được hỗ trợ"}), 400
