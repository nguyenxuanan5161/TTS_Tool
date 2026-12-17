import csv
import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import List

from flask import Blueprint, Response, current_app, jsonify, request, send_file

from backend.services.audio_merger import AudioMerger
from backend.utils.security import safe_resolve_under

bp = Blueprint("api_history", __name__, url_prefix="/api")


def _svcs():
    return current_app.extensions["vbee_services"]


def _dir_size(path: Path) -> int:
    if not path.exists():
        return 0
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


def _delete_job_files(job: dict, out_dir: Path) -> tuple[int, int]:
    deleted_count = 0
    freed_bytes = 0
    files: List[str] = list(job.get("output_files") or [])
    if job.get("final_file") and job["final_file"] not in files:
        files.append(job["final_file"])
    for fname in files:
        if not fname:
            continue
        try:
            target = safe_resolve_under(out_dir, fname)
            if target.exists() and target.is_file():
                freed_bytes += target.stat().st_size
                target.unlink()
                deleted_count += 1
        except Exception:
            continue
    return deleted_count, freed_bytes


@bp.get("/stats")
def get_stats():
    svcs = _svcs()
    db_stats = svcs["db"].get_stats()
    cfg = svcs["config"]
    out_dir = cfg.get_output_dir()
    logs_dir = cfg.logs_dir
    temp_dir = cfg.temp_dir
    ffmpeg_info = AudioMerger(cfg.get("maintenance", "ffmpeg_path", "")).get_status()
    return jsonify(
        {
            "ok": True,
            "data": {
                **db_stats,
                "output_size_bytes": _dir_size(out_dir),
                "logs_size_bytes": _dir_size(logs_dir),
                "temp_size_bytes": _dir_size(temp_dir),
                "output_dir": str(out_dir),
                "ffmpeg": ffmpeg_info,
                "auth": svcs["auth"].get_status(),
            },
        }
    )


@bp.get("/history")
def list_history():
    db = _svcs()["db"]
    search = request.args.get("search", "").strip()
    voice_code = request.args.get("voice_code", "").strip()
    status = request.args.get("status", "").strip()
    date_from = request.args.get("date_from", "").strip()
    date_to = request.args.get("date_to", "").strip()
    limit = min(500, max(1, int(request.args.get("limit", 150))))
    offset = max(0, int(request.args.get("offset", 0)))

    statuses = [s.strip() for s in status.split(",") if s.strip()] if status else None
    rows = db.list_jobs(
        statuses=statuses,
        search=search,
        voice_code=voice_code,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
        offset=offset,
    )
    out_dir = _svcs()["config"].get_output_dir()
    for r in rows:
        fname = r.get("final_file") or ""
        try:
            r["file_exists"] = bool(fname) and safe_resolve_under(out_dir, fname).exists()
        except ValueError:
            r["file_exists"] = False
    return jsonify({"ok": True, "data": rows})


@bp.post("/history/<job_id>/rerun")
def rerun_history(job_id: str):
    svcs = _svcs()
    job = svcs["db"].get_job(job_id)
    if not job:
        return jsonify({"ok": False, "error": "Không tìm thấy bản ghi lịch sử"}), 404
    new_job = svcs["queue"].enqueue(
        text=job["original_text"],
        title=job["title"],
        voice_code=job["voice_code"],
        speed=job["speed"],
        audio_type=job["audio_type"],
        bitrate=job["bitrate"],
        auto_merge=job.get("auto_merge", True),
    )
    return jsonify({"ok": True, "message": f"Đã tạo lại tác vụ '{job['title']}'", "data": new_job}), 201


@bp.delete("/history/<job_id>")
def delete_history_item(job_id: str):
    svcs = _svcs()
    job = svcs["db"].get_job(job_id)
    if not job:
        return jsonify({"ok": False, "error": "Không tìm thấy mục cần xóa"}), 404
    delete_files = request.args.get("delete_files", "false").lower() in ("1", "true", "yes")
    if request.is_json:
        body = request.get_json(silent=True) or {}
        if "delete_files" in body:
            delete_files = bool(body["delete_files"])

    deleted_files = 0
    freed_bytes = 0
    if delete_files:
        deleted_files, freed_bytes = _delete_job_files(job, svcs["config"].get_output_dir())

    svcs["queue"].cancel_job(job_id)
    svcs["db"].delete_job(job_id)
    svcs["logger"].info(
        "History",
        f"Đã xóa bản ghi {job_id} (xóa file đĩa: {delete_files}, số file: {deleted_files})",
    )
    return jsonify(
        {
            "ok": True,
            "message": "Đã xóa mục lịch sử thành công",
            "data": {"deleted_files": deleted_files, "freed_bytes": freed_bytes},
        }
    )


@bp.post("/history/bulk-delete")
def bulk_delete_history():
    svcs = _svcs()
    body = request.get_json(silent=True) or {}
    ids = body.get("ids") or []
    delete_files = bool(body.get("delete_files", False))
    if not isinstance(ids, list) or not ids:
        return jsonify({"ok": False, "error": "Chưa chọn mục nào để xóa"}), 400

    out_dir = svcs["config"].get_output_dir()
    total_files = 0
    total_bytes = 0
    for jid in ids:
        job = svcs["db"].get_job(jid)
        if not job:
            continue
        svcs["queue"].cancel_job(jid)
        if delete_files:
            df, fb = _delete_job_files(job, out_dir)
            total_files += df
            total_bytes += fb

    deleted_rows = svcs["db"].delete_jobs_bulk(ids)
    svcs["logger"].info(
        "History",
        f"Đã xóa hàng loạt {deleted_rows} mục (xóa file đĩa: {delete_files}, số file: {total_files})",
    )
    return jsonify(
        {
            "ok": True,
            "message": f"Đã xóa {deleted_rows} mục thành công",
            "data": {
                "deleted_rows": deleted_rows,
                "deleted_files": total_files,
                "freed_bytes": total_bytes,
            },
        }
    )


@bp.get("/history/export")
def export_history():
    fmt = request.args.get("format", "json").lower()
    rows = _svcs()["db"].list_jobs(limit=2000)
    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            ["id", "title", "voice_code", "speed", "char_count", "chunk_count", "status", "final_file", "file_size", "duration_seconds", "created_at", "error_message"]
        )
        for r in rows:
            writer.writerow(
                [
                    r["id"],
                    r["title"],
                    r["voice_code"],
                    r["speed"],
                    r["char_count"],
                    r["chunk_count"],
                    r["status"],
                    r["final_file"],
                    r["file_size"],
                    r["duration_seconds"],
                    r["created_at"],
                    r["error_message"],
                ]
            )
        return Response(
            "\ufeff" + buf.getvalue(),
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=vbee_history.csv"},
        )
    return Response(
        json.dumps(rows, ensure_ascii=False, indent=2),
        mimetype="application/json; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=vbee_history.json"},
    )


@bp.get("/audio/<job_id>")
def stream_audio(job_id: str):
    svcs = _svcs()
    job = svcs["db"].get_job(job_id)
    if not job or not job.get("final_file"):
        return jsonify({"ok": False, "error": "Không tìm thấy file âm thanh cho tác vụ này"}), 404
    file_name = request.args.get("file") or job["final_file"]
    target = safe_resolve_under(svcs["config"].get_output_dir(), file_name)
    if not target.exists():
        return jsonify({"ok": False, "error": "File âm thanh không còn tồn tại trên ổ đĩa"}), 404
    return send_file(target, conditional=True)


@bp.get("/audio/<job_id>/download")
def download_audio(job_id: str):
    svcs = _svcs()
    job = svcs["db"].get_job(job_id)
    if not job or not job.get("final_file"):
        return jsonify({"ok": False, "error": "Không tìm thấy file âm thanh"}), 404
    file_name = request.args.get("file") or job["final_file"]
    target = safe_resolve_under(svcs["config"].get_output_dir(), file_name)
    if not target.exists():
        return jsonify({"ok": False, "error": "File âm thanh không còn tồn tại trên ổ đĩa"}), 404
    return send_file(target, as_attachment=True, download_name=target.name)


@bp.post("/audio/<job_id>/open-folder")
def open_audio_folder(job_id: str):
    svcs = _svcs()
    job = svcs["db"].get_job(job_id)
    out_dir = svcs["config"].get_output_dir()
    target = out_dir
    if job and job.get("final_file"):
        cand = safe_resolve_under(out_dir, job["final_file"])
        if cand.exists():
            target = cand
    try:
        if sys.platform == "win32":
            if target.is_file():
                subprocess.Popen(["explorer", "/select,", str(target)])
            else:
                os.startfile(str(target))
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target.parent if target.is_file() else target)])
        return jsonify({"ok": True, "message": f"Đã mở thư mục chứa file: {target}"})
    except Exception as exc:
        return jsonify({"ok": False, "error": f"Không thể mở thư mục: {exc}"}), 500


@bp.post("/audio/zip")
def download_audio_zip():
    svcs = _svcs()
    body = request.get_json(silent=True) or {}
    ids = body.get("ids") or []
    if not isinstance(ids, list) or not ids:
        return jsonify({"ok": False, "error": "Chưa chọn mục nào để nén ZIP"}), 400
    out_dir = svcs["config"].get_output_dir()

    mem = io.BytesIO()
    added = 0
    with zipfile.ZipFile(mem, "w", zipfile.ZIP_DEFLATED) as zf:
        seen = set()
        for jid in ids:
            job = svcs["db"].get_job(jid)
            if not job:
                continue
            files = list(job.get("output_files") or [])
            if job.get("final_file") and job["final_file"] not in files:
                files.append(job["final_file"])
            for fname in files:
                if not fname or fname in seen:
                    continue
                try:
                    target = safe_resolve_under(out_dir, fname)
                    if target.exists() and target.is_file():
                        zf.write(target, arcname=target.name)
                        seen.add(fname)
                        added += 1
                except ValueError:
                    continue
    if added == 0:
        return jsonify({"ok": False, "error": "Không có file âm thanh hợp lệ nào để nén"}), 404
    mem.seek(0)
    return send_file(mem, mimetype="application/zip", as_attachment=True, download_name="vbee_audio_bundle.zip")
