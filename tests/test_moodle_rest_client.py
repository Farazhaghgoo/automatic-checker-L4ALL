"""Tests for Moodle REST form encoding, URL safety locks, secret redaction, and error handling."""

from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from urllib import error as urllib_error

from hr_moodle_import.config import ConfigError, load_config
from hr_moodle_import.moodle_client import (
    IndeterminateMoodleError,
    MoodleError,
    MoodleRestClient,
    TargetSiteMismatchError,
    encode_moodle_form_params,
)


class _FakeHttpResponse:
    def __init__(self, body: str) -> None:
        self._bytes = body.encode("utf-8")

    def read(self) -> bytes:
        return self._bytes

    def __enter__(self) -> "_FakeHttpResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class MoodleRestClientTests(unittest.TestCase):
    def test_encode_moodle_form_params_uses_php_brackets(self) -> None:
        pairs = encode_moodle_form_params(
            {
                "wsfunction": "core_user_create_users",
                "users": [{"username": "l4all_emp_1", "createpassword": True}],
            }
        )
        self.assertEqual(
            pairs,
            [
                ("wsfunction", "core_user_create_users"),
                ("users[0][username]", "l4all_emp_1"),
                ("users[0][createpassword]", "1"),
            ],
        )

    def test_safety_lock_rejects_production_hostname_and_mismatched_urls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "prod_mistake.toml"
            cfg_path.write_text(
                '[environment]\nallowed_test_site_url = "https://lms.l4all.it"\n'
                '[moodle]\nbackend = "moodle_rest"\nsite_url = "https://lms.l4all.it"\n',
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError) as ctx:
                load_config(cfg_path)
            self.assertIn("does not look like a test environment", str(ctx.exception))

    def test_verify_target_site_blocks_wrong_reported_siteurl(self) -> None:
        client = MoodleRestClient("https://test-lms.l4all.example", token="supersecret12345")
        fake_json = json.dumps(
            {
                "sitename": "Production LMS",
                "siteurl": "https://lms.l4all.it",
                "release": "4.5",
                "version": "2024100700",
                "functions": [],
            }
        )
        with mock.patch("urllib.request.urlopen", return_value=_FakeHttpResponse(fake_json)):
            with self.assertRaises(TargetSiteMismatchError):
                client.verify_target_site("https://test-lms.l4all.example")

    def test_token_is_sent_in_post_body_never_url_and_redacted_from_errors(self) -> None:
        secret = "tok_9988776655443322"
        client = MoodleRestClient("https://test-lms.l4all.example", token=secret)
        captured_requests = []

        def fake_urlopen(req, timeout=None, context=None):
            captured_requests.append(req)
            raise urllib_error.URLError(f"Failed with {secret} in proxy message")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            with self.assertRaises(IndeterminateMoodleError) as ctx:
                client.create_user(
                    username="l4all_u1",
                    firstname="A",
                    lastname="B",
                    email="a.b@pilot-test.l4all.example",
                    idnumber="E1",
                )
            self.assertNotIn(secret, str(ctx.exception))
            self.assertIn("[REDACTED_TOKEN]", str(ctx.exception))
            self.assertEqual(len(captured_requests), 1)
            self.assertNotIn(secret, captured_requests[0].full_url)
            self.assertNotIn(secret, repr(client))

    def test_moodle_exception_payload_raises_definitive_moodle_error(self) -> None:
        client = MoodleRestClient("https://test-lms.l4all.example", token="tok_test_abc")
        err_body = json.dumps(
            {
                "exception": "invalid_parameter_exception",
                "errorcode": "invalidparameter",
                "message": "Invalid parameter value detected",
            }
        )
        with mock.patch("urllib.request.urlopen", return_value=_FakeHttpResponse(err_body)):
            with self.assertRaises(MoodleError) as ctx:
                client.enrol_user(user_id=42, course_id=11, role_id=5)
            self.assertNotIn("Indeterminate", type(ctx.exception).__name__)
            self.assertIn("invalidparameter", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
