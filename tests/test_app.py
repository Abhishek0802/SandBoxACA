import importlib
import os
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from sandbox_aca.workflow import AgentBusyError, AgentRunResult, StepResult

RESULT = AgentRunResult(
    plan=["Check the input"],
    results=[StepResult(step="Check the input", output="Looks fine.")],
    review="Complete.",
    sandbox_id="test-sandbox",
)


def make_client(test: unittest.TestCase, **env: str) -> TestClient:
    patcher = patch.dict(os.environ, env)
    patcher.start()
    test.addCleanup(patcher.stop)
    import sandbox_aca.main as main

    importlib.reload(main)
    return TestClient(main.app)


class SignedOutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = make_client(
            self,
            AUTH_DISABLED="false",
            ENTRA_TENANT_ID="tenant",
            ENTRA_CLIENT_ID="client",
            ENTRA_CLIENT_SECRET="secret",
            SESSION_SECRET="session",
        )

    def test_health_is_public(self) -> None:
        self.assertEqual(self.client.get("/health").status_code, 200)

    def test_index_redirects_to_login(self) -> None:
        response = self.client.get("/", follow_redirects=False)
        self.assertEqual(response.status_code, 307)
        self.assertEqual(response.headers["location"], "/login")

    def test_api_docs_are_disabled(self) -> None:
        for path in ("/docs", "/redoc", "/openapi.json"):
            self.assertEqual(self.client.get(path).status_code, 404, path)

    def test_security_headers(self) -> None:
        headers = self.client.get("/health").headers
        self.assertIn("script-src 'self'", headers["content-security-policy"])
        self.assertEqual(headers["x-frame-options"], "DENY")
        self.assertIn("max-age", headers["strict-transport-security"])

    def test_agent_list_requires_sign_in(self) -> None:
        self.assertEqual(self.client.get("/api/agents").status_code, 401)

    def test_api_requires_sign_in(self) -> None:
        with patch("sandbox_aca.main.run_agent_workflow", new_callable=AsyncMock) as run:
            response = self.client.post("/api/agents/run", json={"task": "Summarize a project."})
        self.assertEqual(response.status_code, 401)
        run.assert_not_called()


class SignedInTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = make_client(self, AUTH_DISABLED="true")

    def test_run_returns_agent_result(self) -> None:
        with patch("sandbox_aca.main.run_agent_workflow", new_callable=AsyncMock, return_value=RESULT):
            response = self.client.post("/api/agents/run", json={"task": "Summarize a project."})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["results"][0]["output"], "Looks fine.")

    def test_lists_agents_with_sizes_and_policies(self) -> None:
        agents = {a["name"]: a for a in self.client.get("/api/agents").json()}
        self.assertEqual(set(agents), {"summarizer", "planner", "analyst"})
        self.assertEqual(
            [agents[n]["tier"] for n in ("summarizer", "planner", "analyst")],
            ["simple", "medium", "complex"],
        )
        egress = {s["role"]: s["egress"] for s in agents["analyst"]["sandboxes"]}
        self.assertEqual(egress, {"orchestrator": "openai-only", "executor": "no-network"})
        self.assertTrue(agents["analyst"]["security"])

    def test_run_passes_agent_and_data(self) -> None:
        with patch("sandbox_aca.main.run_agent_workflow", new_callable=AsyncMock, return_value=RESULT) as run:
            response = self.client.post(
                "/api/agents/run",
                json={"task": "Which region sells most?", "agent": "analyst", "data": "a,b\n1,2"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(run.call_args.kwargs["agent"], "analyst")
        self.assertEqual(run.call_args.kwargs["data"], "a,b\n1,2")

    def test_unknown_agent_is_rejected(self) -> None:
        response = self.client.post("/api/agents/run", json={"task": "Summarize a project.", "agent": "root"})
        self.assertEqual(response.status_code, 422)

    def test_input_error_returns_422(self) -> None:
        from sandbox_aca.workflow import AgentInputError

        with patch(
            "sandbox_aca.main.run_agent_workflow",
            new_callable=AsyncMock,
            side_effect=AgentInputError("Paste CSV data for the Data Analyst."),
        ):
            response = self.client.post("/api/agents/run", json={"task": "Summarize a project.", "agent": "analyst"})
        self.assertEqual(response.status_code, 422)
        self.assertIn("CSV", response.json()["detail"])

    def test_busy_returns_429(self) -> None:
        with patch(
            "sandbox_aca.main.run_agent_workflow",
            new_callable=AsyncMock,
            side_effect=AgentBusyError("busy"),
        ):
            response = self.client.post("/api/agents/run", json={"task": "Summarize a project."})
        self.assertEqual(response.status_code, 429)


if __name__ == "__main__":
    unittest.main()
