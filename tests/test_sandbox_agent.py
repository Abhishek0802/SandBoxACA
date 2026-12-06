"""Runs the in-sandbox agent script with a fake OpenAI endpoint."""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from sandbox_aca import sandbox_agent


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def fake_openai(replies: list[str], calls: list[dict]):
    def urlopen(request, timeout):
        body = json.loads(request.data)
        calls.append({"body": body, "headers": dict(request.header_items())})
        payload = {
            "choices": [{"message": {"content": replies.pop(0)}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
        }
        return FakeResponse(json.dumps(payload).encode())

    return urlopen


class SandboxAgentTests(unittest.TestCase):
    def run_agent(self, request: dict, replies: list[str]):
        calls: list[dict] = []
        for key in sandbox_agent.usage:
            sandbox_agent.usage[key] = 0
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as file:
            json.dump({"model": "m", **request}, file)
        out = io.StringIO()
        with (
            patch.object(sandbox_agent.urllib.request, "urlopen", fake_openai(replies, calls)),
            patch.object(sys, "argv", ["agent.py", file.name]),
            redirect_stdout(out),
        ):
            sandbox_agent.main()
        return json.loads(out.getvalue()), calls

    def test_summarizer_makes_one_call_without_a_key(self) -> None:
        result, calls = self.run_agent(
            {"mode": "summarizer", "task": "Summarize for a manager.", "data": "Long text."},
            ["Short summary."],
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["results"][0]["output"], "Short summary.")
        self.assertNotIn("Authorization", calls[0]["headers"])

    def test_planner_runs_plan_work_review(self) -> None:
        result, calls = self.run_agent(
            {"mode": "planner", "task": "Plan a review."},
            [json.dumps({"steps": ["a", "b"]}), "did a", "did b", "Looks good."],
        )
        self.assertEqual(len(calls), 4)
        self.assertEqual(result["plan"], ["a", "b"])
        self.assertEqual(result["usage"]["total_tokens"], 600)

    def test_analyst_code_returns_code_only(self) -> None:
        result, calls = self.run_agent(
            {"mode": "analyst_code", "task": "Top region?", "preview": "region,revenue"},
            [json.dumps({"code": "print(1)"})],
        )
        self.assertEqual(result["code"], "print(1)")
        self.assertEqual(calls[0]["body"]["response_format"], {"type": "json_object"})

    def test_budget_includes_tokens_from_earlier_steps(self) -> None:
        with self.assertRaises(SystemExit) as error:
            self.run_agent(
                {
                    "mode": "analyst_report",
                    "task": "Top region?",
                    "code": "",
                    "succeeded": True,
                    "output": "",
                    "max_total_tokens": 1000,
                    "tokens_used": 1000,
                },
                ["never sent"],
            )
        self.assertIn("budget", str(error.exception))

    def test_unknown_mode_is_rejected(self) -> None:
        with self.assertRaises(SystemExit):
            self.run_agent({"mode": "shell", "task": "x"}, [])


if __name__ == "__main__":
    unittest.main()
