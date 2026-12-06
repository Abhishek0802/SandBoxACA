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
CSV = "region,revenue\nNorth,120.5\nNorth,200\nSouth,80\n"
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
    def __init__(
        self,
        exit_code: int = 0,
        stdout: str = RESULT_JSON,
        sandbox_id: str = "sandbox-1",
        responses: list | None = None,
    ) -> None:
        self.sandbox_id = sandbox_id
        self.files: dict[str, str] = {}
        self.command = ""
        self.commands: list[str] = []
        self.task_requests: list[dict] = []
        self.deleted = False
        self.result = SimpleNamespace(exit_code=exit_code, stdout=stdout, stderr="boom")
        # Optional queue of (exit_code, stdout, stderr) answers, one per exec.
        self.responses = list(responses or [])

    async def write_file(self, path: str, content: str) -> None:
        self.files[path] = content
        if path == "/tmp/task.json":
            self.task_requests.append(json.loads(content))

    async def exec(self, command: str, working_directory: str | None = None) -> SimpleNamespace:
        self.command = command
        self.commands.append(command)
        if self.responses:
            code, out, err = self.responses.pop(0)
            return SimpleNamespace(exit_code=code, stdout=out, stderr=err)
        return self.result

    async def delete(self) -> None:
        self.deleted = True


class FakeGroupClient(FakeAsyncContext):
    """Returns the sandbox for the requested role ('agent', 'orchestrator', 'executor')."""

    def __init__(self, sandbox: FakeSandbox | dict[str, FakeSandbox]) -> None:
        self.sandboxes = sandbox if isinstance(sandbox, dict) else None
        self.sandbox = sandbox
        self.options: dict = {}
        self.created: dict[str, dict] = {}

    async def begin_create_sandbox(self, **kwargs: object):
        self.options = kwargs
        role = kwargs["labels"]["role"]
        self.created[role] = kwargs
        sandbox = self.sandboxes[role] if self.sandboxes else self.sandbox

        class Poller:
            async def result(self) -> FakeSandbox:
                return sandbox

        return Poller()


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        workflow._daily_runs.clear()
        workflow._active_users.clear()
        workflow._units_in_use = 0

    async def run_with(self, sandbox, user: str = "alice", agent: str = "planner", data=None):
        group = FakeGroupClient(sandbox)
        with (
            patch.dict(os.environ, ENV),
            patch.object(workflow, "DefaultAzureCredential", return_value=FakeAsyncContext()),
            patch.object(workflow, "SandboxGroupClient", return_value=group),
            patch.object(workflow, "endpoint_for_region", return_value="https://x"),
        ):
            result = await workflow.run_agent_workflow(
                "Review this small project.", user, agent=agent, data=data
            )
            return result, group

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
            {
                "tokens_prompt": 1_000_000,
                "tokens_completion": 1_000_000,
                "sandboxes": [
                    {"cpu_cores": 0.5, "memory_gib": 1, "seconds": 100},
                    {"cpu_cores": 1.0, "memory_gib": 2, "seconds": 10},
                ],
            }
        )
        self.assertAlmostEqual(cost["openai_usd"], 0.40 + 1.60)
        self.assertAlmostEqual(
            cost["sandbox_usd"],
            100 * (0.5 * 0.000024 + 1 * 0.000003) + 10 * (1.0 * 0.000024 + 2 * 0.000003),
        )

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
        workflow._units_in_use = workflow.MAX_CONCURRENT_UNITS
        with self.assertRaises(workflow.AgentBusyError):
            await workflow.run_agent_workflow("Review this small project.")

    async def test_heavy_agent_needs_two_free_units(self) -> None:
        workflow._units_in_use = workflow.MAX_CONCURRENT_UNITS - 1
        with self.assertRaises(workflow.AgentBusyError):
            await self.run_with(self.analyst_sandboxes()[0], agent="analyst", data=CSV)
        result, _ = await self.run_with(FakeSandbox())  # weight 1 still fits
        self.assertEqual(workflow._units_in_use, workflow.MAX_CONCURRENT_UNITS - 1)
        self.assertEqual(result.agent, "planner")

    async def test_each_agent_gets_its_own_size(self) -> None:
        expected = {"summarizer": ("250m", "512Mi"), "planner": ("500m", "1024Mi")}
        for agent, (cpu, memory) in expected.items():
            result, group = await self.run_with(FakeSandbox(), user=agent, agent=agent)
            self.assertEqual((group.options["cpu"], group.options["memory"]), (cpu, memory))
            self.assertEqual(group.options["egress_policy"].host_rules[0].pattern, "api.openai.com")
            self.assertEqual(result.agent, agent)

    async def test_agent_receives_mode_and_token_budget(self) -> None:
        sandbox = FakeSandbox()
        await self.run_with(sandbox, agent="summarizer", data="Some long text to summarize.")
        request = sandbox.task_requests[0]
        self.assertEqual(request["mode"], "summarizer")
        self.assertEqual(request["max_total_tokens"], 5000)
        self.assertEqual(request["data"], "Some long text to summarize.")

    async def test_input_is_checked_against_the_agent(self) -> None:
        with self.assertRaises(workflow.AgentInputError):
            await self.run_with(FakeSandbox(), agent="planner", data="planner takes no data")
        with self.assertRaises(workflow.AgentInputError):
            await self.run_with(FakeSandbox(), agent="analyst", data=None)
        with self.assertRaises(workflow.AgentInputError):
            await self.run_with(FakeSandbox(), agent="summarizer", data="x" * 12_001)
        # Rejected requests use no quota and no slots.
        self.assertEqual(workflow._units_in_use, 0)
        self.assertNotIn("alice", workflow._daily_runs)

    # --- Data Analyst: two sandboxes, generated code only in the no-network one.

    def analyst_sandboxes(self, executor_responses=None):
        def agent_out(**fields):
            usage = {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}
            return (0, json.dumps({**fields, "usage": usage}), "")

        orchestrator = FakeSandbox(
            sandbox_id="orch-1",
            responses=[
                agent_out(code="print('bad'"),
                agent_out(code="print('North: 320.5')"),
                agent_out(review="North has the highest revenue."),
            ],
        )
        executor = FakeSandbox(
            sandbox_id="exec-1",
            responses=executor_responses
            or [(1, "", "SyntaxError: '(' was never closed"), (0, "North: 320.5\n", "")],
        )
        return {"orchestrator": orchestrator, "executor": executor}, orchestrator, executor

    async def test_analyst_runs_code_only_in_no_network_executor(self) -> None:
        sandboxes, orchestrator, executor = self.analyst_sandboxes()
        result, group = await self.run_with(sandboxes, agent="analyst", data=CSV)

        # Sizes and policies per role.
        orch, exe = group.created["orchestrator"], group.created["executor"]
        self.assertEqual((orch["cpu"], orch["memory"]), ("250m", "512Mi"))
        self.assertEqual((exe["cpu"], exe["memory"]), ("1000m", "2048Mi"))
        self.assertEqual(orch["egress_policy"].host_rules[0].pattern, "api.openai.com")
        self.assertEqual(exe["egress_policy"].default_action, "Deny")
        self.assertEqual(exe["egress_policy"].host_rules, [])
        self.assertEqual(exe["egress_policy"].rules, [])  # no secret referenced

        # The executor gets only data and code; never the agent or the task file.
        self.assertEqual(set(executor.files), {"/tmp/data.csv", "/tmp/analysis.py"})
        self.assertEqual(executor.files["/tmp/analysis.py"], "print('North: 320.5')")
        for command in executor.commands:
            self.assertTrue(command.startswith("setpriv --reuid=65534"))
            self.assertIn("prlimit --as=", command)
            self.assertIn("timeout", command)
        # The orchestrator never executes generated code.
        self.assertTrue(all(c == workflow.AGENT_COMMAND for c in orchestrator.commands))

        # Retry after the failure, then the report.
        modes = [r["mode"] for r in orchestrator.task_requests]
        self.assertEqual(modes, ["analyst_code", "analyst_fix", "analyst_report"])
        self.assertIn("SyntaxError", orchestrator.task_requests[1]["error"])
        self.assertEqual(orchestrator.task_requests[2]["tokens_used"], 300)
        self.assertTrue(orchestrator.task_requests[2]["succeeded"])

        self.assertEqual(result.review, "North has the highest revenue.")
        self.assertEqual(result.usage["total_tokens"], 450)
        self.assertEqual(result.sandbox_ids, ["orch-1", "exec-1"])
        self.assertTrue(orchestrator.deleted and executor.deleted)
        self.assertEqual(workflow._daily_runs["alice"][1], 2)  # weight 2

    async def test_analyst_executor_memory_limit_matches_its_size(self) -> None:
        spec = workflow.AGENTS["analyst"].sandboxes[1]
        self.assertIn(f"--as={int(2 * 0.75 * 1024**3)}", workflow.executor_command(spec))

    async def test_analyst_reports_failure_after_max_attempts(self) -> None:
        failing = [(1, "", "NameError")] * workflow.MAX_CODE_ATTEMPTS
        sandboxes, orchestrator, executor = self.analyst_sandboxes(failing)
        orchestrator.responses.insert(2, orchestrator.responses[1])  # one more fix
        result, _ = await self.run_with(sandboxes, agent="analyst", data=CSV)
        self.assertEqual(len(executor.commands), workflow.MAX_CODE_ATTEMPTS)
        self.assertFalse(orchestrator.task_requests[-1]["succeeded"])
        self.assertTrue(executor.deleted)

    async def test_failed_sandbox_creation_deletes_the_other(self) -> None:
        sandboxes, orchestrator, executor = self.analyst_sandboxes()

        class FailingExecutorClient(FakeGroupClient):
            async def begin_create_sandbox(self, **kwargs):
                if kwargs["labels"]["role"] == "executor":
                    raise RuntimeError("quota")
                return await super().begin_create_sandbox(**kwargs)

        with (
            patch.dict(os.environ, ENV),
            patch.object(workflow, "DefaultAzureCredential", return_value=FakeAsyncContext()),
            patch.object(workflow, "SandboxGroupClient", return_value=FailingExecutorClient(sandboxes)),
            patch.object(workflow, "endpoint_for_region", return_value="https://x"),
        ):
            with self.assertRaises(RuntimeError):
                await workflow.run_agent_workflow("Which region?", "alice", agent="analyst", data=CSV)
        self.assertTrue(orchestrator.deleted)
        self.assertEqual(workflow._units_in_use, 0)


if __name__ == "__main__":
    unittest.main()
