from flask import Blueprint, current_app, jsonify, request

bp = Blueprint("api_auth", __name__, url_prefix="/api/auth")


def _auth():
    return current_app.extensions["vbee_services"]["auth"]


@bp.get("/status")
def auth_status():
    profile_id = request.args.get("profile_id")
    return jsonify({"ok": True, "data": _auth().get_status(profile_id=profile_id)})


@bp.get("/profiles")
def list_profiles():
    return jsonify({"ok": True, "data": _auth().list_profiles(), "quota_summary": _auth().get_quota_summary()})


@bp.get("/quota-summary")
def quota_summary():
    return jsonify({"ok": True, "data": _auth().get_quota_summary()})


@bp.post("/profiles")
def create_profile():
    body = request.get_json(silent=True) or {}
    data = _auth().create_profile(
        name=body.get("name", ""),
        access_token=body.get("access_token", ""),
        refresh_token=body.get("refresh_token", ""),
        refresh_payload=body.get("refresh_payload"),
        quota_limit=body.get("quota_limit"),
        quota_remaining=body.get("quota_remaining"),
        enabled=bool(body.get("enabled", True)),
    )
    return jsonify({"ok": True, "message": "Đã tạo profile mới", "data": data}), 201


@bp.put("/profiles/<profile_id>/quota")
def update_profile_quota(profile_id: str):
    body = request.get_json(silent=True) or {}
    data = _auth().update_quota(
        profile_id=profile_id,
        quota_limit=body.get("quota_limit"),
        quota_remaining=body.get("quota_remaining"),
        enabled=body.get("enabled"),
        reset_exhausted=bool(body.get("reset_exhausted", False)),
    )
    return jsonify({"ok": True, "message": "Đã cập nhật hạn mức tài khoản", "data": data})


@bp.post("/profiles/reset-quotas")
def reset_all_quotas():
    count = _auth().reset_all_quotas()
    return jsonify({"ok": True, "message": f"Đã nạp lại hạn mức cho {count} tài khoản", "quota_summary": _auth().get_quota_summary()})


@bp.post("/profiles/sync-quotas")
def sync_all_quotas():
    res = _auth().sync_all_quotas_from_api()
    synced = res["synced"]
    failed = res["failed"]
    msg = f"Đã đồng bộ hạn mức từ Vbee API cho {synced} tài khoản"
    if failed:
        msg += f" ({failed} tài khoản lỗi)"
    return jsonify(
        {
            "ok": synced > 0 or failed == 0,
            "message": msg,
            "data": res,
            "quota_summary": _auth().get_quota_summary(),
        }
    )


@bp.post("/profiles/<profile_id>/sync-quota")
def sync_profile_quota(profile_id: str):
    res = _auth().sync_quota_from_api(profile_id=profile_id)
    if not res.get("ok"):
        return jsonify({"ok": False, "error": res.get("error") or "Không thể đồng bộ hạn mức từ Vbee API", "data": res}), 400
    return jsonify(
        {
            "ok": True,
            "message": res.get("message") or "Đã đồng bộ hạn mức thành công",
            "data": _auth().get_status(profile_id=profile_id),
            "sync": res,
            "quota_summary": _auth().get_quota_summary(),
        }
    )


@bp.post("/profiles/<profile_id>/activate")
def activate_profile(profile_id: str):
    data = _auth().activate_profile(profile_id)
    return jsonify({"ok": True, "message": f"Đã chuyển sang profile '{data['profile_name']}'", "data": data})


@bp.delete("/profiles/<profile_id>")
def delete_profile(profile_id: str):
    deleted = _auth().delete_profile(profile_id)
    if not deleted:
        return jsonify({"ok": False, "error": "Không tìm thấy profile cần xóa"}), 404
    return jsonify({"ok": True, "message": "Đã xóa profile thành công"})


@bp.post("/token")
def update_token():
    body = request.get_json(silent=True) or {}
    data = _auth().update_tokens(
        access_token=body.get("access_token"),
        refresh_token=body.get("refresh_token"),
        refresh_payload=body.get("refresh_payload"),
        name=body.get("name"),
        profile_id=body.get("profile_id"),
        quota_limit=body.get("quota_limit"),
        quota_remaining=body.get("quota_remaining"),
        enabled=body.get("enabled"),
    )
    return jsonify({"ok": True, "message": "Đã lưu thông tin token an toàn", "data": data})


@bp.post("/test")
def test_token():
    body = request.get_json(silent=True) or {}
    res = _auth().test_connection(profile_id=body.get("profile_id"))
    status_code = 200 if res.get("ok") else 400
    return jsonify({"ok": res.get("ok", False), "data": res, "status": _auth().get_status()}), status_code


@bp.post("/refresh")
def refresh_token():
    body = request.get_json(silent=True) or {}
    _auth().refresh_access_token(profile_id=body.get("profile_id"), force=True)
    return jsonify(
        {
            "ok": True,
            "message": "Đã làm mới access_token thành công!",
            "data": _auth().get_status(profile_id=body.get("profile_id")),
        }
    )


@bp.post("/profiles/test-all")
def test_all_profiles():
    res = _auth().test_all_connections()
    msg = f"Kiểm tra kết nối hoàn tất: {res['succeeded']} thành công, {res['failed']} lỗi"
    if res["skipped"]:
        msg += f", {res['skipped']} bỏ qua"
    return jsonify({"ok": True, "message": msg, "data": res, "quota_summary": _auth().get_quota_summary()})


@bp.post("/profiles/refresh-all")
def refresh_all_profiles():
    res = _auth().refresh_all_tokens()
    msg = f"Làm mới token hoàn tất: {res['succeeded']} thành công, {res['failed']} lỗi"
    if res["skipped"]:
        msg += f", {res['skipped']} bỏ qua"
    return jsonify({"ok": True, "message": msg, "data": res, "quota_summary": _auth().get_quota_summary()})


@bp.post("/profiles/bulk-enabled")
def bulk_update_enabled():
    body = request.get_json(silent=True) or {}
    ids = body.get("profile_ids") or []
    enabled = bool(body.get("enabled", True))
    count = _auth().bulk_update_enabled(ids, enabled)
    label = "bật" if enabled else "tắt"
    return jsonify({"ok": True, "message": f"Đã {label} Best-Fit cho {count} tài khoản", "updated": count, "quota_summary": _auth().get_quota_summary()})


@bp.post("/profiles/bulk-delete")
def bulk_delete_profiles():
    body = request.get_json(silent=True) or {}
    ids = body.get("profile_ids") or []
    deleted = _auth().bulk_delete_profiles(ids)
    return jsonify({"ok": True, "message": f"Đã xóa {deleted} tài khoản", "deleted": deleted, "quota_summary": _auth().get_quota_summary()})
