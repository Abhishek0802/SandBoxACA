"""Runs the agent in a fresh Azure Container Apps sandbox.

Security controls:
- The web app never holds the OpenAI key. It is stored once in the Sandbox
  Group secret store (scripts/set_openai_secret.py); the app identity cannot
  read secrets.
- Each sandbox may only reach api.openai.com. The egress proxy adds the key
  only to POST /v1/chat/completions, so other OpenAI APIs get no key.
- The agent runs as the unprivileged 'nobody' user, with a token budget, CPU,
  memory, and time limits. Sandboxes are deleted after each run, and a
  background sweep deletes any that were left behind.
- Per-user limits: one run at a time and a daily cap.
"""

import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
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
DAILY_RUNS_PER_USER = int(os.getenv("DAILY_RUNS_PER_USER", "20"))
RUN_TIMEOUT_SECONDS = 90
STALE_SANDBOX_MINUTES = 10
SANDBOX_LABEL = {"app": "sandbox-aca"}
SANDBOX_CPU_CORES = 0.5
SANDBOX_MEMORY_GIB = 1.0


def _price(name: str, default: str) -> float:
    return float(os.getenv(name, default))


# Prices for the per-run cost estimate (USD). Override with app settings when
# rates change. The sandbox defaults are Container Apps consumption rates used
# as an estimate; confirm sandbox rates in Azure Cost Management.
OPENAI_INPUT_USD_PER_M = _price("OPENAI_INPUT_USD_PER_M", "0.40")
OPENAI_OUTPUT_USD_PER_M = _price("OPENAI_OUTPUT_USD_PER_M", "1.60")
SANDBOX_VCPU_USD_PER_S = _price("SANDBOX_VCPU_USD_PER_S", "0.000024")
SANDBOX_GIB_USD_PER_S = _price("SANDBOX_GIB_USD_PER_S", "0.000003")
OPENAI_HOST = "api.openai.com"
OPENAI_PATH = "/v1/chat/completions"
OPENAI_SECRET_ID = "openai"
OPENAI_SECRET_KEY = "authorization"  # value is "Bearer <key>"
# Run as 'nobody' (uid 65534), not root.
AGENT_COMMAND = (
    "setpriv --reuid=65534 --regid=65534 --clear-groups "
    "python3 /tmp/agent.py /tmp/task.json"
)

_run_slots = asyncio.Semaphore(MAX_CONCURRENT_RUNS)
_active_users: set[str] = set()
# In-memory daily counters; the app runs as a single replica.
_daily_runs: dict[str, tuple[date, int]] = {}


class AgentConfigurationError(RuntimeError):
    """Required configuration is missing."""


class AgentBusyError(RuntimeError):
    """A run limit was reached."""


class AgentWorkflowError(RuntimeError):
    """The sandbox agent failed or returned invalid output."""


class StepResult(BaseModel):
    step: str
    output: str


class AgentRunResult(BaseModel):
    plan: list[str]
    results: list[StepResult]
    review: str
    usage: dict[str, int] = {}
    sandbox_id: str = ""


def _setting(name: str, default: str | None = None) -> str:
    value = os.getenv(name, default or "").strip()
    if not value:
        raise AgentConfigurationError(f"Set {name} before running the agent.")
    return value


def egress_policy() -> EgressPolicy:
    """Deny all egress except api.openai.com; add the key only for chat completions."""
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
                match=EgressRuleMatch(host=OPENAI_HOST, path=OPENAI_PATH, methods=["POST"]),
                action=EgressRuleAction(type="Transform", headers=[auth_header]),
            )
        ],
    )


@asynccontextmanager
async def _group_client():
    async with DefaultAzureCredential() as credential:
        client = SandboxGroupClient(
            endpoint_for_region(_setting("AZURE_REGION", "eastus")),
            credential,
            subscription_id=_setting("AZURE_SUBSCRIPTION_ID"),
            resource_group=_setting("AZURE_RESOURCE_GROUP"),
            sandbox_group=_setting("AZURE_SANDBOX_GROUP"),
        )
        async with client:
            yield client


def _reserve_user_slot(user: str) -> None:
    """Enforce one active run per user and a daily cap; raise AgentBusyError."""
    if user in _active_users:
        raise AgentBusyError("You already have a run in progress.")
    today = date.today()
    day, count = _daily_runs.get(user, (today, 0))
    if day != today:
        count = 0
    if count >= DAILY_RUNS_PER_USER:
        raise AgentBusyError(f"Daily limit of {DAILY_RUNS_PER_USER} runs reached.")
    if _run_slots.locked():
        raise AgentBusyError("All agent slots are busy. Try again shortly.")
    _daily_runs[user] = (today, count + 1)
    _active_users.add(user)


async def run_agent_workflow(task: str, user: str = "anonymous") -> AgentRunResult:
    """Run the agent and write one 'agent_run' log line, whatever happens."""
    run: dict = {
        "run_id": uuid4().hex[:12],
        "user": user,
        "task": task[:200],
        "sandbox_id": None,
    }
    started = time.monotonic()
    outcome = "error"
    reserved = False
    try:
        try:
            _reserve_user_slot(user)
            reserved = True
        except AgentBusyError as exc:
            outcome = "busy"
            run["detail"] = str(exc)
            raise
        async with _run_slots:
            result = await _run_in_sandbox(task, run)
        outcome = "success"
        run["steps"] = len(result.results)
        run.update({f"tokens_{k.split('_')[0]}": v for k, v in result.usage.items()})
        return result
    except AgentWorkflowError:
        outcome = "failed"
        raise
    except Exception as exc:
        run.setdefault("detail", type(exc).__name__)
        raise
    finally:
        if reserved:
            _active_users.discard(user)
        run.update(_cost(run))
        run["outcome"] = outcome
        run["duration_s"] = round(time.monotonic() - started, 1)
        # extra= fields become filterable customDimensions in Application Insights.
        logger.info(
            "agent_run %s",
            json.dumps(run),
            extra={k: v for k, v in run.items() if v is not None},
        )


def _cost(run: dict) -> dict:
    """Estimated USD cost of a run: OpenAI tokens plus sandbox lifetime."""
    openai_usd = (
        run.get("tokens_prompt", 0) * OPENAI_INPUT_USD_PER_M
        + run.get("tokens_completion", 0) * OPENAI_OUTPUT_USD_PER_M
    ) / 1_000_000
    sandbox_usd = run.get("sandbox_seconds", 0) * (
        SANDBOX_CPU_CORES * SANDBOX_VCPU_USD_PER_S
        + SANDBOX_MEMORY_GIB * SANDBOX_GIB_USD_PER_S
    )
    return {
        "openai_usd": round(openai_usd, 6),
        "sandbox_usd": round(sandbox_usd, 6),
        "cost_usd": round(openai_usd + sandbox_usd, 6),
    }


async def _run_in_sandbox(task: str, run: dict) -> AgentRunResult:
    model = _setting("OPENAI_MODEL", "gpt-4.1-mini")

    async with _group_client() as client:
        created_at = time.monotonic()
        poller = await client.begin_create_sandbox(
            disk="python-3.12",
            cpu=f"{int(SANDBOX_CPU_CORES * 1000)}m",
            memory=f"{int(SANDBOX_MEMORY_GIB)}Gi",
            auto_suspend_seconds=60,
            egress_policy=egress_policy(),
            labels={**SANDBOX_LABEL, "run": run["run_id"]},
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
            # Billed lifetime: from the create request until deletion.
            run["sandbox_seconds"] = round(time.monotonic() - created_at, 1)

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


async def delete_stale_sandboxes() -> int:
    """Delete this app's sandboxes older than STALE_SANDBOX_MINUTES."""
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=STALE_SANDBOX_MINUTES)
    deleted = 0
    async with _group_client() as client:
        async for sandbox in client.list_sandboxes(labels=SANDBOX_LABEL):
            created = sandbox.created_at and datetime.fromisoformat(
                sandbox.created_at.replace("Z", "+00:00")
            )
            if created and created < cutoff:
                await client.delete_sandbox(sandbox.id)
                logger.warning("Deleted stale sandbox %s", sandbox.id)
                deleted += 1
    return deleted


async def sweep_stale_sandboxes_forever(interval_seconds: int = 600) -> None:
    while True:
        try:
            await delete_stale_sandboxes()
        except Exception:
            logger.exception("Stale sandbox sweep failed")
        await asyncio.sleep(interval_seconds)
