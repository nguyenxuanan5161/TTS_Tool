import base64
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from backend.app import create_app
from backend.config_manager import ConfigManager
from backend.services.audio_merger import AudioMerger
from backend.services.auth_token import AuthTokenManager
from backend.services.db import Database
from backend.services.logger_service import LoggerService
from backend.services.text_processor import (
    apply_pronunciation_dict,
    normalize_text,
    smart_chunk_text,
    smart_take_chunk,
)
from backend.services.tts_queue import TTSQueueService
from backend.services.vbee_client import VbeeClient
from backend.services.watermark_remover import (
    DEFAULT_WATERMARK_KEYWORDS,
    WatermarkRemover,
    compute_keep_intervals,
    match_watermark_keyword,
)
from backend.utils.security import redact_text, safe_resolve_under


def _make_fake_jwt(exp_offset_seconds: int = 3600, email: str = "demo@example.com") -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(
        json.dumps({"sub": "u-123", "email": email, "iat": int(time.time()), "exp": int(time.time()) + exp_offset_seconds}).encode()
    ).rstrip(b"=").decode()
    sig = base64.urlsafe_b64encode(b"fake_signature_bytes_123456").rstrip(b"=").decode()
    return f"{header}.{payload}.{sig}"


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_smart_chunking_respects_boundaries_and_no_midword_split(self):
        text = (
            "Đây là câu thứ nhất rất rõ ràng để kiểm tra tách đoạn. "
            "Đây là câu thứ hai cũng có độ dài vừa phải! "
            "Còn đây là câu thứ ba nằm trong đoạn văn đầu tiên?\n\n"
            "Đoạn văn thứ hai bắt đầu sau dấu xuống dòng và kết thúc tại đây."
        )
        chunks = smart_chunk_text(text, max_chars=90)
        self.assertGreaterEqual(len(chunks), 3)
        for ch in chunks:
            self.assertLessEqual(len(ch), 90)
        # Reconstructed words must match original words (no mid-word cutting)
        self.assertEqual(" ".join(chunks).split(), text.split())

    def test_normalize_and_pronunciation_dictionary(self):
        raw = "  Xin   chào   AI\u200b   tại   TP.HCM!  "
        norm = normalize_text(raw)
        self.assertEqual(norm, "Xin chào AI tại TP.HCM!")
        replaced = apply_pronunciation_dict(
            norm,
            [
                {"source_term": "AI", "replacement": "ây ai", "is_regex": False, "case_sensitive": True, "enabled": True},
                {"source_term": "TP.HCM", "replacement": "Thành phố Hồ Chí Minh", "is_regex": False, "case_sensitive": False, "enabled": True},
            ],
        )
        self.assertEqual(replaced, "Xin chào ây ai tại Thành phố Hồ Chí Minh!")

    def test_secret_redaction_in_logs(self):
        secret_jwt = _make_fake_jwt(3600)
        secret_refresh = "refresh_super_secret_token_987654321"
        logger = LoggerService(logs_dir=self.root / "logs")
        try:
            logger.info("Test", f"Authorization: Bearer {secret_jwt} Cookie: aivoice_refresh_token={secret_refresh}")
            log_text = (self.root / "logs" / "app.log").read_text(encoding="utf-8")
            self.assertNotIn(secret_jwt, log_text)
            self.assertNotIn(secret_refresh, log_text)
            self.assertIn("Bearer ", log_text)

            redacted = redact_text(f'{{"access_token": "{secret_jwt}"}}')
            self.assertNotIn(secret_jwt, redacted)
        finally:
            logger.close()

    def test_path_traversal_blocked(self):
        base = self.root / "output"
        base.mkdir(parents=True, exist_ok=True)
        valid = safe_resolve_under(base, "test.mp3")
        self.assertEqual(valid.parent, base.resolve())
        with self.assertRaises(ValueError):
            safe_resolve_under(base, "../secret.txt")
        with self.assertRaises(ValueError):
            safe_resolve_under(base, "../../Windows/System32/cmd.exe")

    def test_401_auto_refresh_retry_and_mutex(self):
        cfg = ConfigManager(base_dir=self.root)
        cfg.update({"queue": {"initial_wait_seconds": 0, "poll_interval_seconds": 0.5, "delay_between_requests": 0}})
        logger = LoggerService(logs_dir=self.root / "logs")
        try:
            old_jwt = _make_fake_jwt(7200)
            new_jwt = _make_fake_jwt(14400)
            refresh_jwt = _make_fake_jwt(86400 * 30)

            mock_session = MagicMock()
            refresh_calls = []

            def fake_post(url, json=None, headers=None, cookies=None, timeout=None):
                refresh_calls.append((url, cookies))
                resp = MagicMock()
                resp.status_code = 200
                resp.cookies = {"aivoice_refresh_token": refresh_jwt}
                resp.json.return_value = {"status": 1, "result": {"access_token": new_jwt, "refresh_token": refresh_jwt}}
                return resp

            mock_session.post.side_effect = fake_post

            # First synthesis returns 401, second returns 200 with request_id, progress returns SUCCESS with audio_link
            req_counter = {"synthesis": 0}

            def fake_request(method, url, json=None, headers=None, timeout=None):
                resp = MagicMock()
                if "synthesis" in url:
                    req_counter["synthesis"] += 1
                    if req_counter["synthesis"] == 1:
                        resp.status_code = 401
                        resp.json.return_value = {"status": 0, "error": "Unauthorized"}
                        return resp
                    self.assertEqual(headers["Authorization"], f"Bearer {new_jwt}")
                    resp.status_code = 200
                    resp.json.return_value = {"status": 1, "result": {"request_id": "req_001"}}
                    return resp
                if "/progress" in url:
                    resp.status_code = 200
                    resp.json.return_value = {
                        "status": 1,
                        "result": {"status": "SUCCESS", "progress": 100, "audio_link": "https://s3.example/audio.mp3"},
                    }
                    return resp
                raise AssertionError(f"Unexpected URL: {url}")

            def fake_get(url, timeout=None):
                resp = MagicMock()
                resp.status_code = 200
                resp.content = b"ID3-FAKE-MP3-DATA"
                return resp

            mock_session.request.side_effect = fake_request
            mock_session.get.side_effect = fake_get

            auth = AuthTokenManager(tokens_path=self.root / "data" / "tokens.json", config=cfg, logger=logger, http_session=mock_session)
            auth.update_tokens(access_token=old_jwt, refresh_token=refresh_jwt)

            client = VbeeClient(auth_manager=auth, config=cfg, logger=logger, http_session=mock_session)
            out_file = self.root / "output" / "ok.mp3"
            result = client.synthesize_chunk(text="Xin chào Việt Nam", output_path=out_file, voice_code="hn_female_ngochuyen_full_48k-fhg")

            self.assertEqual(result["request_id"], "req_001")
            self.assertEqual(len(refresh_calls), 1)
            self.assertTrue(out_file.exists())
            self.assertEqual(out_file.read_bytes(), b"ID3-FAKE-MP3-DATA")

            # Verify concurrent refresh mutex reuses refreshed token instead of firing N parallel calls
            refresh_calls.clear()
            refreshed_jwt_2 = _make_fake_jwt(10800)

            def fake_post_2(url, json=None, headers=None, cookies=None, timeout=None):
                time.sleep(0.05)
                refresh_calls.append((url, cookies))
                resp = MagicMock()
                resp.status_code = 200
                resp.cookies = {"aivoice_refresh_token": refresh_jwt}
                resp.json.return_value = {"status": 1, "result": {"access_token": refreshed_jwt_2, "refresh_token": refresh_jwt}}
                return resp

            mock_session.post.side_effect = fake_post_2
            stale = new_jwt
            results = []
            threads = [
                threading.Thread(target=lambda: results.append(auth.refresh_access_token(previous_token=stale)))
                for _ in range(4)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(len(results), 4)
            self.assertTrue(all(tok == refreshed_jwt_2 for tok in results))
            self.assertEqual(len(refresh_calls), 1)
        finally:
            logger.close()

    def test_flask_api_smoke_and_delete_with_disk_file(self):
        app = create_app(base_dir=self.root, start_worker=False)
        svcs = app.extensions["vbee_services"]
        try:
            tc = app.test_client()

            # Home page renders
            r = tc.get("/")
            self.assertEqual(r.status_code, 200)
            self.assertIn("Vbee TTS Tool", r.get_data(as_text=True))

            # Estimate chunks endpoint
            r = tc.post("/api/tts/estimate", json={"text": "Xin chào mọi người. Đây là bài test.", "max_chunk_chars": 50})
            self.assertEqual(r.status_code, 200)
            self.assertGreaterEqual(r.get_json()["data"]["chunk_count"], 1)

            # Diagnostics whitelist enforcement
            r_ok = tc.post("/api/console/exec", json={"command": "help"})
            self.assertEqual(r_ok.status_code, 200)
            r_bad = tc.post("/api/console/exec", json={"command": "rm -rf /"})
            self.assertEqual(r_bad.status_code, 400)

            # Create a dummy completed job + audio file and test delete with delete_files=true
            out_dir = svcs["config"].get_output_dir()
            out_dir.mkdir(parents=True, exist_ok=True)
            dummy_audio = out_dir / "sample_delete.mp3"
            dummy_audio.write_bytes(b"FAKEAUDIO123")

            svcs["db"].create_job(
                {
                    "id": "job_del_1",
                    "title": "Test Delete",
                    "original_text": "Hello",
                    "processed_text": "Hello",
                    "voice_code": "hn_female_ngochuyen_full_48k-fhg",
                    "status": "completed",
                    "final_file": "sample_delete.mp3",
                    "output_files": ["sample_delete.mp3"],
                    "file_size": 12,
                }
            )
            r_del = tc.delete("/api/history/job_del_1?delete_files=true")
            self.assertEqual(r_del.status_code, 200)
            self.assertEqual(r_del.get_json()["data"]["deleted_files"], 1)
            self.assertFalse(dummy_audio.exists())
            self.assertIsNone(svcs["db"].get_job("job_del_1"))
        finally:
            svcs["logger"].close()

    def test_3000_char_lossless_chunking_with_vietnamese_quotes(self):
        sentence = 'Anh ấy mỉm cười nói: "Hôm nay trời đẹp lắm, chúng ta cùng đi dạo nhé!" Rồi cả hai bước ra ngoài phố. '
        long_text = (sentence * 70).strip()  # ~7200 chars
        chunks = smart_chunk_text(long_text, max_chars=3000)
        self.assertEqual(len(chunks), 3)
        for ch in chunks:
            self.assertLessEqual(len(ch), 3000)
            # Must end cleanly on sentence punctuation or closing quote
            self.assertRegex(ch, r'[.!?…"\'”’)\]]$')
        self.assertEqual(" ".join(chunks).split(), long_text.split())

        # Also test smart_take_chunk lossless iteration
        rem = long_text
        taken_all = []
        while rem:
            part, rem = smart_take_chunk(rem, 1200)
            self.assertLessEqual(len(part), 1200)
            taken_all.append(part)
        self.assertEqual(" ".join(taken_all).split(), long_text.split())

    def test_watermark_keyword_matching_and_ffmpeg_cut(self):
        # Positive matches across user keywords
        self.assertIsNotNone(match_watermark_keyword("Giọng đọc được tạo bởi vb chấm vn", DEFAULT_WATERMARK_KEYWORDS))
        self.assertIsNotNone(match_watermark_keyword("Trải nghiệm công nghệ trí tuệ nhân tạo", DEFAULT_WATERMARK_KEYWORDS))
        self.assertIsNotNone(match_watermark_keyword("tạch tù spích bản quyền thuộc về", DEFAULT_WATERMARK_KEYWORDS))
        self.assertIsNotNone(match_watermark_keyword("âm thanh VB-TRIM-VN mới nhất", DEFAULT_WATERMARK_KEYWORDS))
        self.assertIsNotNone(match_watermark_keyword("vB xin chào", DEFAULT_WATERMARK_KEYWORDS))

        # Normal Vietnamese sentence must NOT trigger false positive
        self.assertIsNone(match_watermark_keyword("Hôm nay trời nắng đẹp, tôi đi chợ mua rau và cá.", DEFAULT_WATERMARK_KEYWORDS))

        # Keep interval calculation
        keeps = compute_keep_intervals(total_duration=10.0, remove_intervals=[(0.0, 2.0), (8.5, 10.0)], padding_sec=0.1)
        self.assertEqual(keeps, [(2.1, 8.4)])

        # Real ffmpeg cut test (using imageio-ffmpeg or system ffmpeg)
        cfg = ConfigManager(base_dir=self.root)
        logger = LoggerService(logs_dir=self.root / "logs")
        try:
            merger = AudioMerger(cfg.get("maintenance", "ffmpeg_path", ""))
            ffmpeg = merger.get_ffmpeg_path()
            if ffmpeg:
                import subprocess

                src_mp3 = self.root / "sample_3s.mp3"
                out_mp3 = self.root / "sample_cut.mp3"
                subprocess.run(
                    [ffmpeg, "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=3", "-c:a", "libmp3lame", "-b:a", "128k", str(src_mp3)],
                    capture_output=True,
                    check=True,
                )
                remover = WatermarkRemover(config=cfg, logger=logger)
                ok, msg = remover.cut_intervals_ffmpeg(src_mp3, out_mp3, keep_intervals=[(1.0, 3.0)], bitrate_kbps=128, ffmpeg=ffmpeg)
                self.assertTrue(ok, msg)
                self.assertTrue(out_mp3.exists())
                self.assertGreater(out_mp3.stat().st_size, 1000)
                self.assertLess(out_mp3.stat().st_size, src_mp3.stat().st_size)
        finally:
            logger.close()

    def test_multi_account_best_fit_and_quota_failover(self):
        cfg = ConfigManager(base_dir=self.root)
        cfg.update(
            {
                "tts": {"max_chunk_chars": 3000, "auto_merge_chunks": False},
                "queue": {"initial_wait_seconds": 0, "poll_interval_seconds": 0.5, "delay_between_requests": 0},
                "auth": {"auto_switch_account": True, "adaptive_chunking_by_quota": True},
                "watermark": {"enabled": False},
            }
        )
        logger = LoggerService(logs_dir=self.root / "logs")
        try:
            jwt_a = _make_fake_jwt(3600, "acc_a@example.com")
            jwt_b = _make_fake_jwt(3600, "acc_b@example.com")
            jwt_c = _make_fake_jwt(3600, "acc_c@example.com")

            mock_session = MagicMock()
            used_tokens = []

            def fake_request(method, url, json=None, headers=None, timeout=None):
                resp = MagicMock()
                auth_h = (headers or {}).get("Authorization", "")
                if "synthesis" in url:
                    used_tokens.append(auth_h)
                    # Simulate Acc A returning a Vbee quota-exceeded error on first attempt
                    if auth_h == f"Bearer {jwt_a}":
                        resp.status_code = 400
                        resp.json.return_value = {"status": 0, "error": "Không đủ ký tự (quota exceeded)"}
                        return resp
                    resp.status_code = 200
                    resp.json.return_value = {"status": 1, "result": {"request_id": f"req_{len(used_tokens)}"}}
                    return resp
                if "/progress" in url:
                    resp.status_code = 200
                    resp.json.return_value = {
                        "status": 1,
                        "result": {"status": "SUCCESS", "progress": 100, "audio_link": "https://s3.example/ok.mp3"},
                    }
                    return resp
                raise AssertionError(f"Unexpected URL: {url}")

            def fake_get(url, timeout=None):
                resp = MagicMock()
                resp.status_code = 200
                resp.content = b"ID3-MP3-OK"
                return resp

            mock_session.request.side_effect = fake_request
            mock_session.get.side_effect = fake_get

            auth = AuthTokenManager(tokens_path=self.root / "data" / "tokens.json", config=cfg, logger=logger, http_session=mock_session)
            # Default profile -> Acc A with 100 chars remaining
            auth.update_tokens(name="Acc A", access_token=jwt_a, quota_limit=100, quota_remaining=100, enabled=True)
            # Acc B with 150 chars remaining
            st_b = auth.create_profile(name="Acc B", access_token=jwt_b, quota_limit=150, quota_remaining=150, enabled=True)
            # Acc C with 3000 chars remaining
            st_c = auth.create_profile(name="Acc C", access_token=jwt_c, quota_limit=3000, quota_remaining=3000, enabled=True)

            # Best-Fit unit assertions:
            # 80 chars -> fits Acc A (100), Acc B (150), Acc C (3000) -> picks Acc A (tightest fit!)
            self.assertEqual(auth.select_profile_for_chars(80)["name"], "Acc A")
            # 120 chars -> skips Acc A (100), picks Acc B (150)
            self.assertEqual(auth.select_profile_for_chars(120)["name"], "Acc B")
            # 500 chars -> picks Acc C (3000)
            self.assertEqual(auth.select_profile_for_chars(500)["name"], "Acc C")

            # Run full queue job of 70 chars: Best-Fit tries Acc A first -> Acc A fails with quota error
            # -> Queue marks Acc A exhausted & automatically fails over to Acc B!
            db = Database(db_path=self.root / "data" / "vbee_tts.db")
            client = VbeeClient(auth_manager=auth, config=cfg, logger=logger, http_session=mock_session)
            q = TTSQueueService(db=db, vbee_client=client, config=cfg, logger=logger, auto_start=False)

            job = q.enqueue(text="Xin chào, đây là bài kiểm tra tự động chuyển tài khoản khi hết hạn mức.", title="Failover Test")
            q._process_job(job)

            done_job = db.get_job(job["id"])
            self.assertEqual(done_job["status"], "completed")
            # Acc A was tried first, then failed over to Acc B
            self.assertEqual(used_tokens, [f"Bearer {jwt_a}", f"Bearer {jwt_b}"])

            # Acc A must now be marked exhausted (0 remaining), Acc B deducted by len(text), Acc C untouched (3000)
            profiles = {p["name"]: p for p in auth.list_profiles()}
            self.assertTrue(profiles["Acc A"]["quota_exhausted"])
            self.assertEqual(profiles["Acc A"]["quota_remaining"], 0)
            self.assertEqual(profiles["Acc B"]["quota_remaining"], 150 - len(job["processed_text"]))
            self.assertEqual(profiles["Acc C"]["quota_remaining"], 3000)
            self.assertEqual(st_b["profile_name"], "Acc B")
            self.assertEqual(st_c["profile_name"], "Acc C")
        finally:
            logger.close()

    def test_sync_quota_from_vbee_me_api(self):
        cfg = ConfigManager(base_dir=self.root)
        logger = LoggerService(logs_dir=self.root / "logs")
        try:
            jwt_tok = _make_fake_jwt(3600, "thuthao@example.com")
            mock_session = MagicMock()

            def fake_get(url, headers=None, timeout=None):
                resp = MagicMock()
                resp.status_code = 200
                resp.json.return_value = {
                    "status": 1,
                    "result": {
                        "email": "thuthao@example.com",
                        "bonus_characters": 2979,
                        "remaining_characters": 0,
                        "total_studio_characters": 0,
                        "package_code": "STUDIO-FREE-V3",
                        "studio": {
                            "custom": {"is_locked": False, "remaining_credits": 0},
                            "cycle": {"credits_per_cycle": 0, "remaining_credits": 0},
                            "top_up": {"remaining_credits": 0},
                        },
                        "studio_usage_options": {
                            "freemium_config": {
                                "introductory_daily_credits": 3000,
                                "regular_daily_credits": 3000,
                            }
                        },
                    },
                }
                return resp

            mock_session.get.side_effect = fake_get
            auth = AuthTokenManager(
                tokens_path=self.root / "data" / "tokens.json",
                config=cfg,
                logger=logger,
                http_session=mock_session,
            )
            st = auth.update_tokens(access_token=jwt_tok, quota_limit=3000, quota_remaining=100)
            res = auth.sync_quota_from_api(st["profile_id"])

            self.assertTrue(res["ok"])
            self.assertEqual(res["quota_remaining"], 2979)
            self.assertEqual(res["quota_limit"], 3000)
            self.assertEqual(res["package_code"], "STUDIO-FREE-V3")

            updated = auth.get_status(st["profile_id"])
            self.assertEqual(updated["quota_remaining"], 2979)
            self.assertEqual(updated["quota_limit"], 3000)
            self.assertFalse(updated["quota_exhausted"])
        finally:
            logger.close()

    def test_bulk_auth_operations_and_endpoints(self):
        app = create_app(base_dir=self.root, start_worker=False)
        client = app.test_client()
        auth = app.extensions["vbee_services"]["auth"]
        try:
            jwt1 = _make_fake_jwt(3600, "acc1@example.com")
            jwt2 = _make_fake_jwt(3600, "acc2@example.com")
            r1 = client.post("/api/auth/profiles", json={"name": "Acc 1", "access_token": jwt1, "quota_limit": 3000})
            r2 = client.post("/api/auth/profiles", json={"name": "Acc 2", "access_token": jwt2, "quota_limit": 3000})
            self.assertEqual(r1.status_code, 201)
            self.assertEqual(r2.status_code, 201)
            id1 = r1.get_json()["data"]["profile_id"]
            id2 = r2.get_json()["data"]["profile_id"]

            # Bulk disable Best-Fit
            res_dis = client.post("/api/auth/profiles/bulk-enabled", json={"profile_ids": [id1, id2], "enabled": False})
            self.assertEqual(res_dis.status_code, 200)
            self.assertEqual(res_dis.get_json()["updated"], 2)
            profs = {p["id"]: p for p in client.get("/api/auth/profiles").get_json()["data"]}
            self.assertFalse(profs[id1]["enabled"])
            self.assertFalse(profs[id2]["enabled"])
            self.assertEqual(profs[id1]["email"], "acc1@example.com")
            self.assertIn("connection_state", profs[id1])

            # Bulk enable Best-Fit
            res_en = client.post("/api/auth/profiles/bulk-enabled", json={"profile_ids": [id1], "enabled": True})
            self.assertEqual(res_en.status_code, 200)
            self.assertTrue(auth.get_status(id1)["enabled"])

            # Bulk delete cannot remove ALL profiles
            all_ids = [p["id"] for p in auth.list_profiles()]
            res_bad = client.post("/api/auth/profiles/bulk-delete", json={"profile_ids": all_ids})
            self.assertEqual(res_bad.status_code, 400)

            # Bulk delete subset succeeds
            res_del = client.post("/api/auth/profiles/bulk-delete", json={"profile_ids": [id1, id2]})
            self.assertEqual(res_del.status_code, 200)
            self.assertEqual(res_del.get_json()["deleted"], 2)
            self.assertEqual(len(auth.list_profiles()), 1)

            # Verify index HTML renders cleanly with new auth view elements
            html = client.get("/").get_data(as_text=True)
            self.assertIn('id="authOverviewStrip"', html)
            self.assertIn('id="authProfileTable"', html)
            self.assertIn('id="authDrawerBackdrop"', html)
            self.assertIn('id="authQuickJson"', html)
            self.assertIn('id="btnTestAllTokens"', html)
            self.assertIn('id="btnRefreshAllTokens"', html)
            self.assertIn('id="btnBulkImport"', html)
            self.assertIn('id="authImportBackdrop"', html)
            self.assertIn('id="drawerTokenPreview"', html)
        finally:
            app.extensions["vbee_services"]["logger"].close()

    def test_bulk_import_all_acceptance_scenarios(self):
        app = create_app(base_dir=self.root, start_worker=False)
        client = app.test_client()
        auth = app.extensions["vbee_services"]["auth"]
        try:
            auth.update_tokens(
                name="existing_01",
                access_token=_make_fake_jwt(3600, "existing01@example.com"),
                refresh_token=_make_fake_jwt(86400 * 20, "existing01@example.com"),
                quota_limit=3000,
                quota_remaining=1234,
                enabled=False,
            )
            for i in range(2, 14):
                auth.create_profile(
                    name=f"existing_{i:02d}",
                    access_token=_make_fake_jwt(3600, f"existing{i:02d}@example.com"),
                    refresh_token=_make_fake_jwt(86400 * 20, f"existing{i:02d}@example.com"),
                    quota_limit=3000,
                    quota_remaining=500 + i * 10,
                    enabled=(i % 2 == 0),
                )
            self.assertEqual(len(auth.list_profiles()), 13)

            raw_at_new1 = _make_fake_jwt(86400, "new01@example.com")
            raw_rt_new1 = _make_fake_jwt(86400 * 30, "new01@example.com")
            raw_at_dup1 = _make_fake_jwt(86400, "existing01@example.com")
            raw_rt_dup1 = _make_fake_jwt(86400 * 30, "existing01@example.com")
            raw_at_dup2 = _make_fake_jwt(86400, "existing02@example.com")
            raw_rt_dup2 = _make_fake_jwt(86400 * 30, "existing02@example.com")
            raw_at_no_rt = _make_fake_jwt(86400, "nort@example.com")
            raw_at_expired = _make_fake_jwt(-600, "expired@example.com")
            raw_at_mismatch = _make_fake_jwt(86400, "realjwt@example.com")

            payload = {
                "version": "1.0",
                "exported_at": "2026-12-19T12:00:00Z",
                "accounts": [
                    {
                        "name": "<script>alert(1)</script>New01",
                        "email": "new01@example.com",
                        "access_token": f"Bearer {raw_at_new1}",
                        "refresh_token": f"aivoice_refresh_token={raw_rt_new1}; Path=/",
                        "password": "SUPER_SECRET_PASSWORD_999",
                    },
                    {
                        "name": "should_not_overwrite_name",
                        "email": "existing01@example.com",
                        "access_token": raw_at_dup1,
                        "refresh_token": raw_rt_dup1,
                        "quota_limit": 9999,
                        "quota_remaining": 9999,
                        "enabled": True,
                    },
                    {
                        "email": "existing02@example.com",
                        "access_token": raw_at_dup2,
                        "refresh_token": raw_rt_dup2,
                    },
                    {"email": "broken@example.com"},
                    {"email": "nort@example.com", "access_token": raw_at_no_rt},
                    {"email": "expired@example.com", "access_token": raw_at_expired, "refresh_token": raw_rt_new1},
                    {"email": "badjwt@example.com", "access_token": "not_a_valid_jwt_string", "refresh_token": raw_rt_new1},
                    {"email": "declared_other@example.com", "access_token": raw_at_mismatch, "refresh_token": raw_rt_new1},
                ],
            }

            prev_res = client.post("/api/auth/profiles/import/preview", json={"payload": payload})
            self.assertEqual(prev_res.status_code, 200)
            prev_text = prev_res.get_data(as_text=True)
            self.assertNotIn(raw_at_new1, prev_text)
            self.assertNotIn(raw_rt_new1, prev_text)
            self.assertNotIn("SUPER_SECRET_PASSWORD_999", prev_text)

            prev = prev_res.get_json()["data"]
            items = prev["items"]
            self.assertEqual(prev["counts"]["create"], 1)
            self.assertEqual(prev["counts"]["update"], 2)
            self.assertEqual(prev["counts"]["error"], 1)
            self.assertEqual(prev["counts"]["warning"], 4)
            self.assertEqual(len(auth.list_profiles()), 13)

            selected = [it["index"] for it in items if it["selectable"] and it["default_selected"]]
            commit_res = client.post(
                "/api/auth/profiles/import/commit",
                json={"payload": payload, "conflict_mode": "update_tokens_only", "selected_indices": selected},
            )
            self.assertEqual(commit_res.status_code, 200)
            cdata = commit_res.get_json()
            self.assertEqual(cdata["summary"]["created"], 3)
            self.assertEqual(cdata["summary"]["updated"], 2)
            self.assertEqual(cdata["summary"]["errors"], 1)
            self.assertEqual(cdata["summary"]["skipped"], 2)

            all_profs = auth.list_profiles()
            self.assertEqual(len(all_profs), 16)
            p_ex1 = next(p for p in all_profs if p["name"] == "existing_01")
            self.assertEqual(p_ex1["quota_remaining"], 1234)
            self.assertFalse(p_ex1["enabled"])

            tokens_raw_disk = (self.root / "data" / "tokens.json").read_text(encoding="utf-8")
            self.assertNotIn("SUPER_SECRET_PASSWORD_999", tokens_raw_disk)
            log_text = (self.root / "logs" / "app.log").read_text(encoding="utf-8")
            self.assertNotIn("SUPER_SECRET_PASSWORD_999", log_text)
            self.assertNotIn(raw_at_new1, log_text)
            self.assertNotIn(raw_rt_new1, log_text)
        finally:
            app.extensions["vbee_services"]["logger"].close()

    def test_sync_quota_triggers_daily_online_reset(self):
        cfg = ConfigManager(base_dir=self.root)
        logger = LoggerService(logs_dir=self.root / "logs")
        try:
            jwt_tok = _make_fake_jwt(7200, "thuydai655@gmail.com")
            mock_session = MagicMock()
            state = {"online_called": False, "me_calls": 0}

            def fake_get(url, headers=None, timeout=None):
                if url.endswith("/api/v1/me"):
                    state["me_calls"] += 1
                resp = MagicMock()
                resp.status_code = 200
                if not state["online_called"]:
                    resp.json.return_value = {
                        "status": 1,
                        "result": {
                            "email": "thuydai655@gmail.com",
                            "bonus_characters": 16,
                            "remaining_characters": 0,
                            "last_reset_to_default_at": "2025-11-30T00:49:29.770Z",
                            "package_code": "STUDIO-FREE-V3",
                            "studio_usage_options": {"freemium_config": {"regular_daily_credits": 3000}},
                        },
                    }
                else:
                    resp.json.return_value = {
                        "status": 1,
                        "result": {
                            "email": "thuydai655@gmail.com",
                            "bonus_characters": 3000,
                            "remaining_characters": 0,
                            "last_reset_to_default_at": "2026-12-19T09:06:51.043Z",
                            "package_code": "STUDIO-FREE-V3",
                            "studio_usage_options": {"freemium_config": {"regular_daily_credits": 3000}},
                        },
                    }
                return resp

            def fake_post(url, json=None, headers=None, timeout=None, **kwargs):
                if "/api/v1/online" in url and json == {"isInitial": True}:
                    state["online_called"] = True
                resp = MagicMock()
                resp.status_code = 200
                resp.json.return_value = {"status": 1}
                return resp

            mock_session.get.side_effect = fake_get
            mock_session.post.side_effect = fake_post

            auth = AuthTokenManager(
                tokens_path=self.root / "data" / "tokens.json",
                config=cfg,
                logger=logger,
                http_session=mock_session,
            )
            st = auth.update_tokens(name="thuydai655", access_token=jwt_tok, quota_limit=3000, quota_remaining=16)
            res = auth.sync_quota_from_api(st["profile_id"], online_wait_seconds=0)

            self.assertTrue(res["ok"])
            self.assertTrue(state["online_called"])
            self.assertEqual(state["me_calls"], 2)
            self.assertEqual(res["quota_remaining"], 3000)
            self.assertEqual(auth.get_status(st["profile_id"])["quota_remaining"], 3000)
        finally:
            logger.close()


if __name__ == "__main__":
    unittest.main()
