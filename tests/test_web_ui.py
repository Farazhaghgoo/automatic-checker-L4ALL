"""Tests for the simple localhost HR web upload screen (`web_ui.py`)."""

from __future__ import annotations

from pathlib import Path
import re
import shutil
import tempfile
import threading
import unittest
from urllib import parse as urllib_parse
from urllib import request as urllib_request

from hr_moodle_import.web_ui import create_http_server


REPO_ROOT = Path(__file__).resolve().parent.parent
SEED_PATH = REPO_ROOT / "samples" / "simulated_moodle_seed.json"
SAMPLE_CSV = REPO_ROOT / "samples" / "hr_learners_fictional.csv"


class WebUiTests(unittest.TestCase):
    def test_upload_preview_apply_and_download_report_via_browser_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            shutil.copyfile(SEED_PATH, root / "seed.json")
            cfg_path = root / "config" / "local_demo.toml"
            cfg_path.write_text(
                """
[environment]
name = "ui-test"
allowed_test_site_url = "https://test-lms.l4all.example"

[moodle]
backend = "simulated"
site_url = "https://test-lms.l4all.example"
simulated_state_file = "var/sim.json"
simulated_seed_file = "seed.json"

[validation]
allowed_recipient_domains = ["pilot-test.l4all.example"]
""",
                encoding="utf-8",
            )

            server = create_http_server(project_root=root, host="127.0.0.1", port=0, default_config=cfg_path)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_port}"
            try:
                # 1. GET home page and extract CSRF token
                with urllib_request.urlopen(f"{base_url}/") as resp:
                    home_html = resp.read().decode("utf-8")
                self.assertIn("HR-to-Moodle Learner Importer", home_html)
                m = re.search(r'name="csrf_token" value="([a-f0-9]+)"', home_html)
                self.assertIsNotNone(m)
                csrf = m.group(1)

                # 2. POST multipart CSV to /preview
                boundary = "----TestBoundary987654"
                csv_bytes = SAMPLE_CSV.read_bytes()
                body = (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="csrf_token"\r\n\r\n{csrf}\r\n'
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="config_name"\r\n\r\nlocal_demo.toml\r\n'
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="csv_file"; filename="hr_learners_fictional.csv"\r\n'
                    f"Content-Type: text/csv\r\n\r\n"
                ).encode("utf-8") + csv_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

                req_prev = urllib_request.Request(
                    f"{base_url}/preview",
                    data=body,
                    headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                    method="POST",
                )
                with urllib_request.urlopen(req_prev) as resp:
                    prev_html = resp.read().decode("utf-8")
                self.assertIn("Preview only", prev_html)
                self.assertIn("Chiara Ferri", prev_html)
                staged_match = re.search(r'name="staged_id" value="([a-f0-9]+)"', prev_html)
                self.assertIsNotNone(staged_match)
                staged_id = staged_match.group(1)

                # 3. POST /apply to execute the import
                apply_data = urllib_parse.urlencode(
                    {
                        "csrf_token": csrf,
                        "staged_id": staged_id,
                        "config_name": "local_demo.toml",
                    }
                ).encode("utf-8")
                req_apply = urllib_request.Request(f"{base_url}/apply", data=apply_data, method="POST")
                with urllib_request.urlopen(req_apply) as resp:
                    apply_html = resp.read().decode("utf-8")
                self.assertIn("Import finished", apply_html)
                dl_match = re.search(r'href="/download/([a-f0-9]+)"', apply_html)
                self.assertIsNotNone(dl_match)
                rep_id = dl_match.group(1)

                # 4. Download the Excel CSV report
                with urllib_request.urlopen(f"{base_url}/download/{rep_id}") as resp:
                    dl_bytes = resp.read()
                self.assertTrue(dl_bytes.startswith(b"\xef\xbb\xbf"))
                self.assertIn("Chiara Ferri", dl_bytes.decode("utf-8-sig"))
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
