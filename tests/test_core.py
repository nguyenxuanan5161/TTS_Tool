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
from backend.services.auth_token import AuthTokenManager
from backend.services.logger_service import LoggerService
from backend.services.text_processor import apply_pronunciation_dict, normalize_text, smart_chunk_text
from backend.services.vbee_client import VbeeClient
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
            old_jwt = _make_fake_jwt(3600)
            new_jwt = _make_fake_jwt(7200)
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


if __name__ == "__main__":
    unittest.main()
