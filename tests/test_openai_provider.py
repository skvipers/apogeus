import json
import unittest
from unittest.mock import Mock

from apogeus.gateway import Gateway, GatewayError
from apogeus.llm.providers import OpenAIProvider, ProviderError


class OpenAIProviderTests(unittest.TestCase):
    def setUp(self):
        self.gateway = Mock(spec=Gateway)
        self.gateway.has_secret.return_value = True
        self.provider = OpenAIProvider(self.gateway, "test-model", 12)

    def reply(self, *parts):
        self.gateway.request.return_value = (200, json.dumps({
            "status": "completed",
            "output": [{"type": "reasoning"},
                       {"type": "message", "content": list(parts)}],
        }).encode())

    def test_prompt_image_and_text(self):
        self.reply({"type": "output_text", "text": "Привет"})
        answer = self.provider.complete("role", "question", [("image/png", b"test")])
        self.assertEqual((answer.text, answer.provider), ("Привет", "openai"))
        request = self.gateway.request.call_args.kwargs
        self.assertEqual(request["headers"], {"Authorization": "Bearer {secret:OPENAI_API_KEY}"})
        self.assertEqual(request["timeout"], 12)
        body = request["json_body"]
        self.assertEqual(body["instructions"], "role")
        self.assertEqual(body["model"], "test-model")
        self.assertFalse(body["store"])
        self.assertNotIn("tools", body)
        self.assertEqual(body["input"][0]["content"][1]["image_url"], "data:image/png;base64,dGVzdA==")

    def test_web_keeps_citations(self):
        self.reply({"type": "output_text", "text": "Result", "annotations": [
            {"type": "url_citation", "url": "https://example.com"}]})
        answer, _ = self.provider.web("question")
        self.assertEqual(answer, "Result\n\nhttps://example.com")
        self.assertEqual(self.gateway.request.call_args.kwargs["json_body"]["tools"],
                         [{"type": "web_search"}])

    def test_missing_secret_stops_before_request(self):
        self.gateway.has_secret.return_value = False
        with self.assertRaisesRegex(ProviderError, "OPENAI_API_KEY"):
            self.provider.complete("", "question")
        self.gateway.request.assert_not_called()

    def test_gateway_failure_uses_provider_error(self):
        self.gateway.request.side_effect = GatewayError("TimeoutError")
        with self.assertRaisesRegex(ProviderError, "TimeoutError"):
            self.provider.complete("", "question")
