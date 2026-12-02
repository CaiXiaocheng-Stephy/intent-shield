"""兼容HTTP协议保护测试；不调用真实远程模型。"""
import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from ai_client import AIError, MAX_RESPONSE_BYTES, ai_status, request_json
from batch_parser import system_prompt
from fixtures import SOURCE, output as model_output, envelope

def request_model(source, config):
    return request_json(source, config, system_prompt())

class TransportTest(unittest.TestCase):
    def setUp(self):
        self.config = {"AI_BASE_URL": "https://model.example/v1", "AI_API_KEY": "test-secret", "AI_MODEL": "test-model", "AI_TIMEOUT_SECONDS": 5}

    def respond(self, raw):
        opener = unittest.mock.MagicMock()
        opener.open.return_value.__enter__.return_value.read.return_value = raw
        return patch("ai_client.build_opener", return_value=opener)

    def test_good_response(self):
        with self.respond(envelope()):
            result, metadata = request_model(SOURCE, self.config)
        self.assertEqual(result, model_output())
        self.assertEqual(metadata["usage"]["total_tokens"], 400)
        self.assertNotIn("test-secret", json.dumps(metadata))

    def test_missing_configuration_does_not_call_http(self):
        with patch("ai_client.build_opener") as p, self.assertRaises(AIError) as e:
            request_model(SOURCE, {})
        self.assertEqual(e.exception.code, "ai_not_configured")
        p.assert_not_called()

    def test_untrusted_plain_http_not_configured(self):
        self.config["AI_BASE_URL"] = "http://remote.example/v1"
        self.assertFalse(ai_status(self.config)["configured"])

    def test_url_credentials_not_accepted(self):
        self.config["AI_BASE_URL"] = "https://user:password@example.com/v1"
        self.assertFalse(ai_status(self.config)["configured"])

    def test_malformed_json(self):
        with self.respond(b"not json"), self.assertRaises(AIError):
            request_model(SOURCE, self.config)

    def test_truncated_generation_not_accepted(self):
        raw = envelope(choices=[{"finish_reason": "length", "message": {"content": "{}"}}])
        with self.respond(raw), self.assertRaises(AIError):
            request_model(SOURCE, self.config)

    def test_duplicate_json_keys_not_accepted(self):
        raw = envelope(choices=[{"finish_reason": "stop", "message": {"content": '{"intent":"authorize","intent":"not_authorize"}'}}])
        with self.respond(raw), self.assertRaises(AIError):
            request_model(SOURCE, self.config)

    def test_oversized_response(self):
        with self.respond(b"x" * (MAX_RESPONSE_BYTES + 1)), self.assertRaises(AIError):
            request_model(SOURCE, self.config)

    def test_http_errors_are_sanitized(self):
        for status, code in ((401, "ai_auth_failed"), (403, "ai_auth_failed"), (429, "ai_rate_limited"), (500, "ai_http_error"), (302, "ai_http_error")):
            with self.subTest(status=status):
                opener = unittest.mock.MagicMock()
                opener.open.side_effect = HTTPError(self.config["AI_BASE_URL"], status, "test-secret", {}, io.BytesIO(b"test-secret"))
                with patch("ai_client.build_opener", return_value=opener), self.assertRaises(AIError) as e:
                    request_model(SOURCE, self.config)
                self.assertEqual(e.exception.code, code)
                self.assertNotIn("test-secret", str(e.exception))

    def test_timeouts_and_connection_errors(self):
        for error, code in ((TimeoutError(), "ai_timeout"), (URLError(TimeoutError()), "ai_timeout"), (URLError("test-secret"), "ai_connection_failed")):
            opener = unittest.mock.MagicMock()
            opener.open.side_effect = error
            with patch("ai_client.build_opener", return_value=opener), self.assertRaises(AIError) as e:
                request_model(SOURCE, self.config)
            self.assertEqual(e.exception.code, code)
