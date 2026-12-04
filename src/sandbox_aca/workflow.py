"""Runs the agent in a fresh Azure Container Apps sandbox.

The web app never holds the OpenAI key. The key is stored once in the Sandbox
Group secret store (see scripts/set_openai_secret.py). Each sandbox may only
reach api.openai.com, and the egress proxy adds the Authorization header from
that secret, so code inside the sandbox cannot read the key either.
"""

import asyncio
import json
import logging
import os
import time
from importlib.resources import files
from uuid import uuid4

from azure.containerapps.sandbox import (
    EgressHeader,
    EgressHeaderValueRef,
    EgressHostRule,
    EgressPolicy,
    EgressRule,
    EgressRuleAction,
    EgressRuleMatch,
    EgressSecretRef,
    endpoint_for_region,
)
from azure.containerapps.sandbox.aio import SandboxGroupClient
from azure.identity.aio import DefaultAzureCredential
from pydantic import BaseModel, ValidationError

logger = logging.getLogger(__name__)

MAX_CONCURRENT_RUNS = 3
RUN_TIMEOUT_SECONDS = 180
OPENAI_HOST = "api.openai.com"
OPENAI_SECRET_ID = "openai"
OPENAI_SECRET_KEY = "authorization"  # value is "Bearer <key>"
AGENT_COMMAND = "python3 /tmp/agent.py /tmp/task.json"

_run_slots = asyncio.Semaphore(MAX_CONCURRENT_RUNS)


class AgentConfigurationError(RuntimeError):
    """Required configuration is missing."""


class AgentBusyError(RuntimeError):
    """All run slots are in use."""


class AgentWorkflowError(RuntimeError):
    """The sandbox agent failed or returned invalid output."""


class StepResult(BaseModel):
    step: str
    output: str


class AgentRunResult(BaseModel):
    plan: list[str]
    results: list[StepResult]
    review: str
    sandbox_id: str = ""


def _setting(name: str, default: str | None = None) -> str:
    value = os.getenv(name, default or "").strip()
    if not value:
        raise AgentConfigurationError(f"Set {name} before running the agent.")
    return value


def egress_policy() -> EgressPolicy:
    """Deny all egress except api.openai.com, adding the key from the secret."""
    auth_header = EgressHeader(
        operation="Set",
        name="Authorization",
        value_ref=EgressHeaderValueRef(
            secret_ref=EgressSecretRef(
                secret_id=OPENAI_SECRET_ID,
                secret_key=OPENAI_SECRET_KEY,
            )
        ),
    )
    return EgressPolicy(
        default_action="Deny",
        traffic_inspection="Full",
        host_rules=[EgressHostRule(pattern=OPENAI_HOST, action="Allow")],
        rules=[
            EgressRule(
                name="openai-auth",
                match=EgressRuleMatch(host=OPENAI_HOST),
                action=EgressRuleAction(type="Transform", headers=[auth_header]),
            )
        ],
    )


async def run_agent_workflow(task: str, user: str = "anonymous") -> AgentRunResult:
    """Run the agent and write one 'agent_run' JSON log line, whatever happens."""
    run: dict = {
        "run_id": uuid4().hex[:12],
        "user": user,
        "task": task[:200],
        "sandbox_id": None,
    }
    started = time.monotonic()
    outcome = "error"
    try:
        if _run_slots.locked():
            outcome = "busy"
            raise AgentBusyError("All agent slots are busy. Try again shortly.")
        async with _run_slots:
            result = await _run_in_sandbox(task, run)
        outcome = "success"
        run["steps"] = len(result.results)
        return result
    except AgentWorkflowError:
        outcome = "failed"
        raise
    except Exception as exc:
        run.setdefault("detail", type(exc).__name__)
        raise
    finally:
        run["outcome"] = outcome
        run["duration_s"] = round(time.monotonic() - started, 1)
        # extra= fields become filterable customDimensions in Application Insights.
        logger.info(
            "agent_run %s",
            json.dumps(run),
            extra={k: v for k, v in run.items() if v is not None},
        )


async def _run_in_sandbox(task: str, run: dict) -> AgentRunResult:
    region = _setting("AZURE_REGION", "eastus")
    model = _setting("OPENAI_MODEL", "gpt-4.1-mini")

    async with DefaultAzureCredential() as credential:
        client = SandboxGroupClient(
            endpoint_for_region(region),
            credential,
            subscription_id=_setting("AZURE_SUBSCRIPTION_ID"),
            resource_group=_setting("AZURE_RESOURCE_GROUP"),
            sandbox_group=_setting("AZURE_SANDBOX_GROUP"),
        )
        async with client:
            poller = await client.begin_create_sandbox(
                disk="python-3.12",
                cpu="500m",
                memory="1Gi",
                auto_suspend_seconds=60,
                egress_policy=egress_policy(),
                labels={"app": "sandbox-aca", "run": run["run_id"]},
                polling_timeout=60,
            )
            sandbox = await poller.result()
            run["sandbox_id"] = sandbox.sandbox_id
            try:
                async with asyncio.timeout(RUN_TIMEOUT_SECONDS):
                    agent_script = (
                        files("sandbox_aca")
                        .joinpath("sandbox_agent.py")
                        .read_text(encoding="utf-8")
                    )
                    await sandbox.write_file("/tmp/agent.py", agent_script)
                    await sandbox.write_file(
                        "/tmp/task.json", json.dumps({"task": task, "model": model})
                    )
                    execution = await sandbox.exec(AGENT_COMMAND)
            except TimeoutError as exc:
                run["detail"] = "timeout"
                raise AgentWorkflowError(
                    f"The sandbox agent exceeded {RUN_TIMEOUT_SECONDS} seconds."
                ) from exc
            finally:
                try:
                    await sandbox.delete()
                except Exception:
                    logger.exception("Could not delete sandbox %s", sandbox.sandbox_id)

    if execution.exit_code != 0:
        run["detail"] = (execution.stderr or "").strip()[-300:]
        raise AgentWorkflowError("The sandbox agent failed. Check the server logs.")

    try:
        result = AgentRunResult.model_validate_json(execution.stdout)
    except ValidationError as exc:
        run["detail"] = "invalid output"
        raise AgentWorkflowError("The sandbox agent returned invalid output.") from exc
    result.sandbox_id = sandbox.sandbox_id
    return result
