import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from sandbox_aca import workflow

RESULT_JSON = json.dumps(
    {
        "plan": ["Check the input"],
        "results": [{"step": "Check the input", "output": "Looks fine."}],
        "review": "Complete.",
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }
)
ENV = {
    "AZURE_SUBSCRIPTION_ID": "sub",
    "AZURE_RESOURCE_GROUP": "rg",
    "AZURE_SANDBOX_GROUP": "group",
    "AZURE_REGION": "eastus",
}


class FakeAsyncContext:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


class FakeSandbox:
    sandbox_id = "sandbox-1"

    def __init__(self, exit_code: int = 0, stdout: str = RESULT_JSON) -> None:
        self.files: dict[str, str] = {}
        self.command = ""
        self.deleted = False
        self.result = SimpleNamespace(exit_code=exit_code, stdout=stdout, stderr="boom")

    async def write_file(self, path: str, content: str) -> None:
        self.files[path] = content

    async def exec(self, command: str) -> SimpleNamespace:
        self.command = command
        return self.result

    async def delete(self) -> None:
        self.deleted = True


class FakeGroupClient(FakeAsyncContext):
    def __init__(self, sandbox: FakeSandbox) -> None:
        self.sandbox = sandbox
        self.options: dict = {}

    async def begin_create_sandbox(self, **kwargs: object):
        self.options = kwargs
        sandbox = self.sandbox

        class Poller:
            async def result(self) -> FakeSandbox:
                return sandbox

        return Poller()


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        workflow._daily_runs.clear()
        workflow._active_users.clear()

    async def run_with(self, sandbox: FakeSandbox, user: str = "alice"):
        group = FakeGroupClient(sandbox)
        with (
            patch.dict(os.environ, ENV),
            patch.object(workflow, "DefaultAzureCredential", return_value=FakeAsyncContext()),
            patch.object(workflow, "SandboxGroupClient", return_value=group),
            patch.object(workflow, "endpoint_for_region", return_value="https://x"),
        ):
            return await workflow.run_agent_workflow("Review this small project.", user), group

    async def test_runs_agent_in_sandbox_and_deletes_it(self) -> None:
        sandbox = FakeSandbox()
        result, group = await self.run_with(sandbox)

        self.assertEqual(result.sandbox_id, "sandbox-1")
        self.assertEqual(result.results[0].output, "Looks fine.")
        self.assertIn("/tmp/agent.py", sandbox.files)
        self.assertNotIn("Bearer", json.dumps(sandbox.files))
        self.assertTrue(sandbox.deleted)
        self.assertTrue(sandbox.command.startswith("setpriv --reuid=65534"))
        self.assertEqual(result.usage["total_tokens"], 15)

    async def test_egress_allows_only_openai_and_injects_key_from_secret(self) -> None:
        policy = workflow.egress_policy()
        self.assertEqual(policy.default_action, "Deny")
        self.assertEqual([r.pattern for r in policy.host_rules], ["api.openai.com"])
        header = policy.rules[0].action.headers[0]
        self.assertEqual(header.name, "Authorization")
        self.assertIsNone(header.value)
        self.assertEqual(header.value_ref.secret_ref.secret_id, "openai")
        match = policy.rules[0].match
        self.assertEqual((match.path, match.methods), ("/v1/chat/completions", ["POST"]))

    async def test_failed_agent_raises_and_still_deletes(self) -> None:
        sandbox = FakeSandbox(exit_code=1)
        with self.assertRaises(workflow.AgentWorkflowError):
            await self.run_with(sandbox)
        self.assertTrue(sandbox.deleted)

    async def test_logs_one_line_per_successful_run(self) -> None:
        with self.assertLogs("sandbox_aca.workflow", "INFO") as logs:
            await self.run_with(FakeSandbox())
        entry = json.loads(logs.output[-1].split("agent_run ", 1)[1])
        self.assertEqual(entry["outcome"], "success")
        self.assertEqual(entry["sandbox_id"], "sandbox-1")
        self.assertEqual(entry["steps"], 1)
        self.assertEqual(entry["tokens_total"], 15)
        self.assertIn("sandbox_seconds", entry)
        # 10 input + 5 output tokens at the default OpenAI prices.
        self.assertAlmostEqual(entry["openai_usd"], (10 * 0.40 + 5 * 1.60) / 1e6, places=6)
        self.assertAlmostEqual(entry["cost_usd"], entry["openai_usd"] + entry["sandbox_usd"], places=6)

    async def test_cost_formula(self) -> None:
        cost = workflow._cost(
            {"tokens_prompt": 1_000_000, "tokens_completion": 1_000_000, "sandbox_seconds": 100}
        )
        self.assertAlmostEqual(cost["openai_usd"], 0.40 + 1.60)
        self.assertAlmostEqual(cost["sandbox_usd"], 100 * (0.5 * 0.000024 + 1 * 0.000003))

    async def test_logs_failure_with_detail(self) -> None:
        with self.assertLogs("sandbox_aca.workflow", "INFO") as logs:
            with self.assertRaises(workflow.AgentWorkflowError):
                await self.run_with(FakeSandbox(exit_code=1))
        entry = json.loads(logs.output[-1].split("agent_run ", 1)[1])
        self.assertEqual(entry["outcome"], "failed")
        self.assertEqual(entry["detail"], "boom")

    async def test_one_active_run_per_user(self) -> None:
        workflow._active_users.add("alice")
        with self.assertRaises(workflow.AgentBusyError):
            await self.run_with(FakeSandbox(), user="alice")
        result, _ = await self.run_with(FakeSandbox(), user="bob")
        self.assertEqual(result.sandbox_id, "sandbox-1")

    async def test_daily_limit_per_user(self) -> None:
        with patch.object(workflow, "DAILY_RUNS_PER_USER", 2):
            await self.run_with(FakeSandbox())
            await self.run_with(FakeSandbox())
            with self.assertRaises(workflow.AgentBusyError):
                await self.run_with(FakeSandbox())
        self.assertNotIn("alice", workflow._active_users)

    async def test_stale_sandboxes_are_deleted(self) -> None:
        old = SimpleNamespace(id="old", created_at="2020-01-01T00:00:00Z")
        new = SimpleNamespace(id="new", created_at="2999-01-01T00:00:00Z")
        deleted: list[str] = []

        class Client(FakeAsyncContext):
            async def list_sandboxes(self, labels):
                for sandbox in (old, new):
                    yield sandbox

            async def delete_sandbox(self, sandbox_id):
                deleted.append(sandbox_id)

        with (
            patch.dict(os.environ, ENV),
            patch.object(workflow, "DefaultAzureCredential", return_value=FakeAsyncContext()),
            patch.object(workflow, "SandboxGroupClient", return_value=Client()),
            patch.object(workflow, "endpoint_for_region", return_value="https://x"),
        ):
            self.assertEqual(await workflow.delete_stale_sandboxes(), 1)
        self.assertEqual(deleted, ["old"])

    async def test_busy_when_all_slots_taken(self) -> None:
        slots = workflow._run_slots
        for _ in range(workflow.MAX_CONCURRENT_RUNS):
            await slots.acquire()
        try:
            with self.assertRaises(workflow.AgentBusyError):
                await workflow.run_agent_workflow("Review this small project.")
        finally:
            for _ in range(workflow.MAX_CONCURRENT_RUNS):
                slots.release()


if __name__ == "__main__":
    unittest.main()
