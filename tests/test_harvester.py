import base64
import json
import tempfile
import time
import unittest
from pathlib import Path

from harvester.app import create_harvester_app
from harvester.parser import build_export_package, parse_accounts_text


def _make_jwt(exp_offset_seconds: int, email: str) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(
        json.dumps({"email": email, "exp": int(time.time()) + exp_offset_seconds}).encode()
    ).rstrip(b"=").decode()
    return f"{header}.{payload}.fake_sig_123456"


class HarvesterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.temp_dir = Path(self.tmp.name) / "harvester_temp"

    def tearDown(self):
        self.tmp.cleanup()

    def test_parse_accounts_formats_and_dedup(self):
        raw = """
        # Comment line
        email,password,name
        acc1@gmail.com|PassOne123
        acc2@gmail.com:PassTwo456
        acc3@gmail.com,PassThree789,CustomLabel
        ACC1@GMAIL.COM|DuplicateIgnored
        invalid_line_without_pwd
        """
        parsed = parse_accounts_text(raw)
        self.assertEqual(len(parsed), 3)
        self.assertEqual(parsed[0]["email"], "acc1@gmail.com")
        self.assertEqual(parsed[0]["password"], "PassOne123")
        self.assertEqual(parsed[0]["name"], "acc1")
        self.assertEqual(parsed[1]["email"], "acc2@gmail.com")
        self.assertEqual(parsed[2]["name"], "CustomLabel")

    def test_harvest_flow_export_masking_and_wipe(self):
        app = create_harvester_app(temp_dir=self.temp_dir)
        client = app.test_client()
        mgr = app.extensions["harvester"]

        # 1. Load accounts via API
        res_load = client.post(
            "/api/accounts/load",
            json={
                "text": "\n".join(
                    [
                        "full@example.com|SecretPassFull!",
                        "atonly@example.com|SecretPassAtOnly!",
                        "mismatch@example.com|SecretPassMismatch!",
                    ]
                )
            },
        )
        self.assertEqual(res_load.status_code, 200)
        self.assertEqual(res_load.get_json()["data"]["added"], 3)

        # 2. Verify /api/state NEVER exposes passwords
        st_raw = client.get("/api/state").get_data(as_text=True)
        self.assertNotIn("SecretPassFull!", st_raw)
        self.assertNotIn("SecretPassAtOnly!", st_raw)
        self.assertNotIn("SecretPassMismatch!", st_raw)

        # 3. Simulate semi-auto harvesting via collector_fn
        at_full = _make_jwt(86400, "full@example.com")
        rt_full = _make_jwt(86400 * 30, "full@example.com")
        at_only = _make_jwt(86400, "atonly@example.com")
        at_wrong = _make_jwt(86400, "someone_else@example.com")

        def fake_collector(acc):
            em = acc["email"]
            if em == "full@example.com":
                return {"access_token": f"Bearer {at_full}", "refresh_token": f"aivoice_refresh_token={rt_full}"}
            if em == "atonly@example.com":
                return {"access_token": at_only, "refresh_token": ""}
            return {"access_token": at_wrong, "refresh_token": rt_full}

        mgr.start(collector_fn=fake_collector)
        mgr._worker_thread.join(timeout=5)

        st = client.get("/api/state").get_json()["data"]
        self.assertFalse(st["running"])
        self.assertEqual(st["counts"]["done_full"], 1)
        self.assertEqual(st["counts"]["done_at_only"], 1)
        self.assertEqual(st["counts"]["mismatch"], 1)

        # Verify raw tokens & passwords are NEVER leaked in /api/state or logs
        st_text = client.get("/api/state").get_data(as_text=True)
        self.assertNotIn(at_full, st_text)
        self.assertNotIn(rt_full, st_text)
        self.assertNotIn("SecretPassFull!", st_text)

        # 4. Single export (clean JSON, zero password)
        full_id = next(a["id"] for a in st["accounts"] if a["email"] == "full@example.com")
        r_single = client.post(f"/api/export/single/{full_id}")
        self.assertEqual(r_single.status_code, 200)
        single_pkg = r_single.get_json()["data"]
        self.assertEqual(single_pkg["email"], "full@example.com")
        self.assertEqual(single_pkg["access_token"], at_full)
        self.assertEqual(single_pkg["refresh_token"], rt_full)
        self.assertNotIn("password", single_pkg)

        # 5. Batch export default (only done_full) vs include_at_only=True
        r_batch_strict = client.post("/api/export/batch", json={"include_at_only": False})
        self.assertEqual(r_batch_strict.status_code, 200)
        b_strict = r_batch_strict.get_json()["data"]
        self.assertEqual(b_strict["version"], "1.0")
        self.assertEqual(len(b_strict["accounts"]), 1)
        self.assertEqual(b_strict["accounts"][0]["email"], "full@example.com")
        self.assertNotIn("password", json.dumps(b_strict))

        r_batch_all = client.post("/api/export/batch", json={"include_at_only": True})
        self.assertEqual(r_batch_all.status_code, 200)
        b_all = r_batch_all.get_json()["data"]
        self.assertEqual(len(b_all["accounts"]), 2)  # full + atonly (mismatch excluded!)

        # 6. Download endpoint returns valid JSON attachment
        r_dl = client.get("/api/export/download?include_at_only=0")
        self.assertEqual(r_dl.status_code, 200)
        self.assertIn("attachment; filename=vbee_tokens_export_", r_dl.headers.get("Content-Disposition", ""))
        dl_json = json.loads(r_dl.get_data(as_text=True))
        self.assertEqual(len(dl_json["accounts"]), 1)
        self.assertNotIn("SecretPassFull!", r_dl.get_data(as_text=True))

        # 7. Wipe session removes all RAM accounts, logs, and temp files
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        (self.temp_dir / "temp_artifact.json").write_text("{}", encoding="utf-8")
        r_wipe = client.post("/api/session/wipe")
        self.assertEqual(r_wipe.status_code, 200)
        self.assertEqual(r_wipe.get_json()["data"]["cleared_accounts"], 3)
        self.assertEqual(r_wipe.get_json()["data"]["removed_temp_items"], 1)
        self.assertEqual(len(client.get("/api/state").get_json()["data"]["accounts"]), 0)
        self.assertEqual(list(self.temp_dir.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
