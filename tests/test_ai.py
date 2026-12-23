import json
import os
import subprocess
import unittest
from unittest import mock

from provisionguard import ai

SCHEMA = {"type": "object"}


def completed(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


class AskJsonTest(unittest.TestCase):
    def ask(self, run_result, provider="claude-code"):
        with mock.patch.dict(os.environ, {"AI_PROVIDER": provider}), \
                mock.patch("provisionguard.ai.subprocess.run", return_value=run_result) as run:
            return ai.ask_json("system", "prompt", SCHEMA), run

    def test_ai_off_by_default(self):
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch("provisionguard.ai.subprocess.run") as run:
            self.assertIsNone(ai.ask_json("s", "p", SCHEMA))
        run.assert_not_called()

    def test_structured_output_is_used(self):
        envelope = {"type": "result", "is_error": False, "result": "", "structured_output": {"summary": "ok"}}
        result, run = self.ask(completed(json.dumps(envelope)))
        self.assertEqual(result, {"summary": "ok"})

        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")  # every tool disabled
        self.assertNotIn("--bare", cmd)  # --bare would ignore the OAuth token
        self.assertEqual(json.loads(cmd[cmd.index("--json-schema") + 1]), SCHEMA)
        self.assertEqual(run.call_args.kwargs["input"], "prompt")
        self.assertNotEqual(run.call_args.kwargs["cwd"], os.getcwd())  # empty temp dir, not the repo

    def test_fenced_json_in_result_text(self):
        envelope = {"is_error": False, "result": 'Here you go:\n```json\n{"summary": "fenced"}\n```'}
        result, _ = self.ask(completed(json.dumps(envelope)))
        self.assertEqual(result, {"summary": "fenced"})

    def test_failures_return_none(self):
        cases = [
            completed("", returncode=1, stderr="Invalid API key"),
            completed(json.dumps({"is_error": True, "result": "usage limit reached"})),
            completed("not json"),
            completed(json.dumps({"is_error": False, "result": "no json here"})),
        ]
        for case in cases:
            with self.subTest(case=case):
                result, _ = self.ask(case)
                self.assertIsNone(result)

    def test_missing_cli_returns_none(self):
        with mock.patch.dict(os.environ, {"AI_PROVIDER": "claude-code"}), \
                mock.patch("provisionguard.ai.subprocess.run", side_effect=FileNotFoundError("claude")):
            self.assertIsNone(ai.ask_json("s", "p", SCHEMA))

    def test_unknown_provider_returns_none(self):
        result, run = self.ask(completed("{}"), provider="mystery")
        self.assertIsNone(result)
        run.assert_not_called()



AZURE = {"AI_PROVIDER": "azure-openai", "AZURE_OPENAI_ENDPOINT": "https://my-ai.openai.azure.com/",
         "AI_MODEL": "gpt-4.1-mini", "AZURE_OPENAI_TOKEN": "entra-token"}
DIAGRAM_LIKE = {"type": "object", "properties": {
    "summary": {"type": "string"},
    "nodes": {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "string"}},
                                         "required": ["id"]}}},
    "required": ["summary"]}


def reply(content, finish="stop", refusal=None):
    response = mock.MagicMock()
    body = {"choices": [{"finish_reason": finish, "message": {"content": content, "refusal": refusal}}]}
    response.__enter__.return_value.read.return_value = json.dumps(body).encode()
    return response


class AzureOpenAITest(unittest.TestCase):
    def ask(self, response=None, env=AZURE, error=None):
        with mock.patch.dict(os.environ, env, clear=True), mock.patch("sys.stderr"), \
                mock.patch("urllib.request.urlopen", return_value=response, side_effect=error) as urlopen:
            return ai.ask_json("system", "prompt", DIAGRAM_LIKE), urlopen

    def test_request(self):
        result, urlopen = self.ask(reply('{"summary": "hub and spoke", "nodes": []}'))
        self.assertEqual(result, {"summary": "hub and spoke", "nodes": []})
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://my-ai.openai.azure.com/openai/v1/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer entra-token")
        body = json.loads(request.data)
        self.assertEqual(body["model"], "gpt-4.1-mini")
        self.assertEqual([m["role"] for m in body["messages"]], ["system", "user"])
        schema = body["response_format"]["json_schema"]
        self.assertTrue(schema["strict"])
        self.assertFalse(schema["schema"]["additionalProperties"])
        self.assertEqual(schema["schema"]["required"], ["summary", "nodes"])
        self.assertFalse(schema["schema"]["properties"]["nodes"]["items"]["additionalProperties"])
        self.assertNotIn("additionalProperties", DIAGRAM_LIKE)  # the checks' own schema is left alone

    def test_failures_return_none(self):
        error = ai.urllib.error.HTTPError("u", 403, "Forbidden", {}, mock.MagicMock(read=lambda: b"no access"))
        for response, env, err in ((reply("{}", finish="length"), AZURE, None),
                                   (reply(None, refusal="no"), AZURE, None),
                                   (reply("not json"), AZURE, None),
                                   (None, AZURE, error),
                                   (None, dict(AZURE, AZURE_OPENAI_TOKEN=""), None),
                                   (None, dict(AZURE, AZURE_OPENAI_TOKEN="$(AZURE_OPENAI_TOKEN)"), None),
                                   (None, dict(AZURE, AZURE_OPENAI_ENDPOINT="http://plain"), None)):
            self.assertIsNone(self.ask(response, env, err)[0])

    def test_endpoint_pasted_from_the_portal(self):
        env = dict(AZURE, AZURE_OPENAI_ENDPOINT="https://my-ai.services.ai.azure.com/openai/v1/responses")
        _, urlopen = self.ask(reply("{}"), env)
        self.assertEqual(urlopen.call_args.args[0].full_url,
                         "https://my-ai.services.ai.azure.com/openai/v1/chat/completions")

    def test_names(self):
        for env, expected in ((AZURE, "Azure OpenAI (gpt-4.1-mini)"), ({"AI_PROVIDER": "claude-code"}, "Claude"),
                              ({}, "AI")):
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(ai.name(), expected)


if __name__ == "__main__":
    unittest.main()
