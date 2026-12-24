"""No outbound connections: validate actual message conversion and HTTP errors."""
import base64
import importlib.util
import logging
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

# Load actual converter with a harmless logger, not the application's DB/.env.
log = types.ModuleType("app.log.logger")
log.get_message_converter_logger = lambda: logging.getLogger("rx-image-test")
src = Path(__file__).resolve().parents[1] / "app/handler/message_converter.py"
spec = importlib.util.spec_from_file_location("rx_converter_isolated", src)
converter = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, {"app.log.logger": log}):
    spec.loader.exec_module(converter)


class InlineImageBoundary(unittest.TestCase):
    def setUp(self):
        # Synthetic header bytes; signature validation is not full image decoding.
        self.png = base64.b64encode(b"\x89PNG\r\n\x1a\nexample").decode()
        self.app = FastAPI()
        @self.app.post("/convert")
        async def convert(payload: dict):
            messages, _ = converter.OpenAIMessageConverter().convert(payload["messages"], payload["model"])
            return messages
        self.client = TestClient(self.app)

    def send(self, content, model="test-image"):
        return self.client.post("/convert", json={"model": model, "messages": [{"role": "user", "content": content}]})

    def test_remote_and_local_urls_rejected_without_fetch(self):
        with patch("socket.create_connection", side_effect=AssertionError("Unexpected socket")):
            for url in ("https://example.invalid/a", "http://127.0.0.1/example", "file:///example", "http://[::1]/"):
                with self.subTest(url=url):
                    r = self.send([{"type": "image_url", "image_url": {"url": url}}])
                    self.assertEqual(r.status_code, 400)
                    self.assertNotIn(url, r.text)
            self.assertEqual(self.send("look ![example](http://example.invalid/a)").status_code, 400)

    def test_inline_image_and_surrounding_markdown_text(self):
        url = "data:image/png;base64," + self.png
        r = self.send([{"type": "image_url", "image_url": {"url": url}}])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()[0]["parts"][0]["inline_data"]["data"], self.png)
        r = self.send("before ![image]("+url+") after")
        self.assertEqual(r.status_code, 200)
        parts = r.json()[0]["parts"]
        self.assertEqual(parts[0]["text"], "before ")
        self.assertEqual(parts[2]["text"], " after")

    def test_malformed_or_mismatched_images(self):
        for value in ("data:image/png;base64,!", "data:image/jpeg;base64,"+self.png,
                      "data:image/svg+xml;base64,"+self.png, "data:image/png;base64,", "data:image/png,abc"):
            self.assertEqual(self.send([{"type":"image_url","image_url":{"url":value}}]).status_code, 400)
        self.assertEqual(self.send([{"type":"image_url","image_url":"invalid"}]).status_code, 400)

    def test_oversized_payload_refused_before_decode(self):
        with patch.object(converter, "MAX_INLINE_IMAGE_BYTES", 9):
            r = self.send([{"type":"image_url","image_url":{"url":"data:image/png;base64,"+self.png}}])
            self.assertEqual(r.status_code, 413)

    def test_text_model_markdown_remains_text(self):
        text = "read ![link](https://example.invalid/a)"
        self.assertEqual(self.send(text, "text-model").json()[0]["parts"][0]["text"], text)

if __name__ == "__main__":
    unittest.main()
