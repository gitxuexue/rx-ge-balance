"""Targeted access log privacy regression; all examples are synthetic."""
import logging
import unittest
from app.log.logger import AccessLogFormatter

class LogBoundary(unittest.TestCase):
    def test_opaque_query_credentials_are_removed(self):
        formatter = AccessLogFormatter("%(message)s")
        record = logging.LogRecord("test", logging.INFO, __file__, 1,
            'GET /v1/models?key=opaque-example&access_token=another-example HTTP/1.1 200', (), None)
        message = formatter.format(record)
        self.assertIn("GET /v1/models?[redacted]", message)
        self.assertIn("200", message)
        self.assertNotIn("opaque-example", message)
        self.assertNotIn("another-example", message)

    def test_bearer_and_proxy_userinfo_are_removed(self):
        formatter = AccessLogFormatter("%(message)s")
        record = logging.LogRecord("test", logging.INFO, __file__, 1,
            'Bearer synthetic-token https://synthetic-user:synthetic-password@example.invalid/path', (), None)
        message = formatter.format(record)
        self.assertNotIn("synthetic-token", message)
        self.assertNotIn("synthetic-password", message)
        self.assertNotIn("synthetic-user", message)
        self.assertIn("example.invalid/path", message)

if __name__ == "__main__":
    unittest.main()
