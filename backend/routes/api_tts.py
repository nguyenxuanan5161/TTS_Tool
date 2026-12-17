from flask import Blueprint, current_app, jsonify, request

from backend.services.text_processor import parse_uploaded_file, preprocess_and_chunk

bp = Blueprint("api_tts", __name__, url_prefix="/api")


def _svcs():
    return current_app.extensions["vbee_services"]


@bp.get("/voices")
def get_voices():
    cfg = _svcs()["config"]
    return jsonify({"ok": True, "data": cfg.get_voices_data().get("voices", [])})


@bp.post("/tts/estimate")
def estimate_tts():
    body = request.get_json(silent=True) or {}
    text = body.get("text", "")
    cfg = _svcs()["config"]
    db = _svcs()["db"]
    tts_cfg = cfg.get_all().get("tts", {})

    max_chars = int(body.get("max_chunk_chars") or tts_cfg.get("max_chunk_chars", 1500))
    do_norm = bool(body.get("normalize_text", tts_cfg.get("normalize_text", True)))
    use_dict = bool(body.get("apply_dictionary", tts_cfg.get("apply_dictionary", True)))
    dict_entries = db.list_dictionary() if use_dict else []

    result = preprocess_and_chunk(
        text,
        max_chars=max_chars,
        do_normalize=do_norm,
        dictionary_entries=dict_entries,
    )
    return jsonify({"ok": True, "data": result})


@bp.post("/tts/single")
def create_single_tts():
    body = request.get_json(silent=True) or {}
    queue_svc = _svcs()["queue"]
    job = queue_svc.enqueue(
        text=body.get("text", ""),
        title=body.get("title", ""),
        voice_code=body.get("voice_code"),
        speed=body.get("speed"),
        audio_type=body.get("audio_type"),
        bitrate=body.get("bitrate"),
        auto_merge=body.get("auto_merge"),
        max_chunk_chars=body.get("max_chunk_chars"),
    )
    return jsonify({"ok": True, "message": "Đã thêm tác vụ vào hàng đợi", "data": job}), 201


@bp.post("/tts/parse-file")
def parse_batch_file():
    if "file" not in request.files:
        return jsonify({"ok": False, "error": "Chưa chọn file để tải lên"}), 400
    f = request.files["file"]
    if not f.filename:
        return jsonify({"ok": False, "error": "Tên file không hợp lệ"}), 400
    split_mode = request.form.get("split_mode", "auto")
    raw_bytes = f.read()
    if len(raw_bytes) > 15 * 1024 * 1024:
        return jsonify({"ok": False, "error": "File vượt quá giới hạn 15MB"}), 400
    items = parse_uploaded_file(f.filename, raw_bytes, split_mode=split_mode)
    return jsonify({"ok": True, "data": {"filename": f.filename, "items": items, "count": len(items)}})


@bp.post("/tts/batch")
def create_batch_tts():
    body = request.get_json(silent=True) or {}
    items = body.get("items") or []
    if not isinstance(items, list) or not items:
        return jsonify({"ok": False, "error": "Danh sách mục hàng loạt không hợp lệ hoặc đang trống"}), 400
    queue_svc = _svcs()["queue"]
    common = {
        "voice_code": body.get("voice_code"),
        "speed": body.get("speed"),
        "audio_type": body.get("audio_type"),
        "bitrate": body.get("bitrate"),
        "auto_merge": body.get("auto_merge"),
        "max_chunk_chars": body.get("max_chunk_chars"),
    }
    created = queue_svc.enqueue_batch(items, common)
    return jsonify(
        {
            "ok": True,
            "message": f"Đã thêm {len(created)} tác vụ vào hàng đợi",
            "data": created,
        }
    ), 201


# --- Queue endpoints ---
@bp.get("/queue")
def list_queue():
    db = _svcs()["db"]
    queue_svc = _svcs()["queue"]
    status_filter = request.args.get("status", "").strip()
    statuses = [s.strip() for s in status_filter.split(",") if s.strip()] if status_filter else None
    jobs = db.list_jobs(statuses=statuses, limit=250)
    return jsonify({"ok": True, "data": {"jobs": jobs, "monitor": queue_svc.get_monitor_state()}})


@bp.post("/queue/pause-all")
def queue_pause_all():
    _svcs()["queue"].pause_all()
    return jsonify({"ok": True, "message": "Đã tạm dừng toàn bộ hàng đợi"})


@bp.post("/queue/resume-all")
def queue_resume_all():
    _svcs()["queue"].resume_all()
    return jsonify({"ok": True, "message": "Đã tiếp tục chạy hàng đợi"})


@bp.post("/queue/cancel-all")
def queue_cancel_all():
    n = _svcs()["queue"].cancel_all()
    return jsonify({"ok": True, "message": f"Đã hủy {n} tác vụ đang chờ/chạy"})


@bp.post("/queue/retry-failed")
def queue_retry_failed():
    n = _svcs()["queue"].retry_failed_and_interrupted()
    return jsonify({"ok": True, "message": f"Đã đưa {n} tác vụ lỗi/gián đoạn vào hàng đợi thử lại"})


@bp.post("/queue/<job_id>/pause")
def queue_pause_job(job_id: str):
    job = _svcs()["queue"].pause_job(job_id)
    if not job:
        return jsonify({"ok": False, "error": "Không tìm thấy tác vụ"}), 404
    return jsonify({"ok": True, "message": "Đã tạm dừng tác vụ", "data": job})


@bp.post("/queue/<job_id>/resume")
def queue_resume_job(job_id: str):
    job = _svcs()["queue"].resume_job(job_id)
    if not job:
        return jsonify({"ok": False, "error": "Không tìm thấy tác vụ"}), 404
    return jsonify({"ok": True, "message": "Đã tiếp tục tác vụ", "data": job})


@bp.post("/queue/<job_id>/cancel")
def queue_cancel_job(job_id: str):
    job = _svcs()["queue"].cancel_job(job_id)
    if not job:
        return jsonify({"ok": False, "error": "Không tìm thấy tác vụ"}), 404
    return jsonify({"ok": True, "message": "Đã hủy tác vụ", "data": job})


@bp.post("/queue/<job_id>/retry")
def queue_retry_job(job_id: str):
    job = _svcs()["queue"].retry_job(job_id)
    if not job:
        return jsonify({"ok": False, "error": "Không tìm thấy tác vụ"}), 404
    return jsonify({"ok": True, "message": "Đã đưa tác vụ vào hàng đợi thử lại", "data": job})


# --- Presets ---
@bp.get("/presets")
def list_presets():
    return jsonify({"ok": True, "data": _svcs()["db"].list_presets()})


@bp.post("/presets")
def create_preset():
    body = request.get_json(silent=True) or {}
    name = (body.get("name") or "").strip()
    if not name:
        return jsonify({"ok": False, "error": "Tên preset không được để trống"}), 400
    preset = _svcs()["db"].create_preset(
        name=name,
        voice_code=body.get("voice_code", "hn_female_ngochuyen_full_48k-fhg"),
        speed=float(body.get("speed", 1.0)),
        audio_type=body.get("audio_type", "mp3"),
        bitrate=int(body.get("bitrate", 128)),
    )
    return jsonify({"ok": True, "message": f"Đã lưu preset '{name}'", "data": preset}), 201


@bp.delete("/presets/<int:preset_id>")
def delete_preset(preset_id: int):
    ok = _svcs()["db"].delete_preset(preset_id)
    if not ok:
        return jsonify({"ok": False, "error": "Không tìm thấy preset"}), 404
    return jsonify({"ok": True, "message": "Đã xóa preset"})


# --- Pronunciation Dictionary ---
@bp.get("/dictionary")
def list_dictionary():
    return jsonify({"ok": True, "data": _svcs()["db"].list_dictionary()})


@bp.post("/dictionary")
def upsert_dictionary():
    body = request.get_json(silent=True) or {}
    src = (body.get("source_term") or "").strip()
    rep = body.get("replacement", "")
    if not src:
        return jsonify({"ok": False, "error": "Từ/cụm từ gốc không được để trống"}), 400
    entry = _svcs()["db"].upsert_dictionary_entry(
        source_term=src,
        replacement=str(rep),
        is_regex=bool(body.get("is_regex", False)),
        case_sensitive=bool(body.get("case_sensitive", False)),
        enabled=bool(body.get("enabled", True)),
    )
    return jsonify({"ok": True, "message": "Đã lưu mục từ điển phát âm", "data": entry}), 201


@bp.delete("/dictionary/<int:entry_id>")
def delete_dictionary(entry_id: int):
    ok = _svcs()["db"].delete_dictionary_entry(entry_id)
    if not ok:
        return jsonify({"ok": False, "error": "Không tìm thấy mục từ điển"}), 404
    return jsonify({"ok": True, "message": "Đã xóa mục từ điển"})
