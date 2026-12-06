"""Runs agents in fresh Azure Container Apps sandboxes.

Each agent has a profile in agents.py: sandbox size, time limit, token budget,
and security policy. Security controls:
- The web app never holds the OpenAI key. It is stored once in the Sandbox
  Group secret store (scripts/set_openai_secret.py); the app identity cannot
  read secrets.
- Sandboxes that call the model may only reach api.openai.com. The egress proxy
  adds the key only to POST /v1/chat/completions.
- Model-generated code (Data Analyst) runs in a separate sandbox with no
  network access and no secrets, as 'nobody', under process limits.
- Agents run as the unprivileged 'nobody' user, with token, CPU, memory, and
  time limits. Sandboxes are deleted after each run, and a background sweep
  deletes any that were left behind.
- Per-user limits: one run at a time and a daily quota; a shared pool limits
  concurrent load. Heavier agents use more of both.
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

from sandbox_aca.agents import AGENTS, DEFAULT_AGENT, AgentProfile, SandboxSpec

logger = logging.getLogger(__name__)

# Shared pool of concurrency units; an agent takes `weight` units per run.
MAX_CONCURRENT_UNITS = 3
# Daily quota per user, in the same units (a Data Analyst run counts as 2).
DAILY_RUNS_PER_USER = int(os.getenv("DAILY_RUNS_PER_USER", "20"))
STALE_SANDBOX_MINUTES = 10
SANDBOX_LABEL = {"app": "sandbox-aca"}

# Data Analyst: generated-code limits inside the no-network executor.
MAX_CODE_ATTEMPTS = 3
CODE_TIMEOUT_SECONDS = 60
CODE_MEMORY_FRACTION = 0.75
MAX_OUTPUT_CHARS = 6000
PREVIEW_LINES = 15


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
DROP_PRIVILEGES = "setpriv --reuid=65534 --regid=65534 --clear-groups"
# Run as 'nobody' (uid 65534), not root.
AGENT_COMMAND = f"{DROP_PRIVILEGES} python3 /tmp/agent.py /tmp/task.json"

_units_in_use = 0
_active_users: set[str] = set()
# In-memory daily counters; the app runs as a single replica.
_daily_runs: dict[str, tuple[date, int]] = {}


class AgentConfigurationError(RuntimeError):
    """Required configuration is missing."""


class AgentInputError(ValueError):
    """The request does not fit the chosen agent."""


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
    review: str = ""
    usage: dict[str, int] = {}
    agent: str = ""
    sandbox_id: str = ""
    sandbox_ids: list[str] = []


def _setting(name: str, default: str | None = None) -> str:
    value = os.getenv(name, default or "").strip()
    if not value:
        raise AgentConfigurationError(f"Set {name} before running the agent.")
    return value


def egress_policy() -> EgressPolicy:
    """'openai-only': deny all egress except api.openai.com; add the key only for chat completions."""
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


def no_egress_policy() -> EgressPolicy:
    """'no-network': deny every host and reference no secret."""
    return EgressPolicy(default_action="Deny")


EGRESS_POLICIES = {"openai-only": egress_policy, "no-network": no_egress_policy}


def executor_command(spec: SandboxSpec) -> str:
    """Run untrusted generated code as 'nobody' with process limits."""
    memory_bytes = int(spec.memory_gib * CODE_MEMORY_FRACTION * 1024**3)
    return (
        f"{DROP_PRIVILEGES} "
        f"prlimit --as={memory_bytes} --nproc=64 --nofile=64 --fsize=10485760 --core=0 "
        f"timeout --kill-after=5 {CODE_TIMEOUT_SECONDS} "
        "python3 -I /tmp/analysis.py"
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


def get_profile(agent: str) -> AgentProfile:
    try:
        return AGENTS[agent]
    except KeyError:
        raise AgentInputError(f"Unknown agent {agent!r}.") from None


def validate_input(profile: AgentProfile, data: str | None) -> None:
    if data and not profile.max_data_chars:
        raise AgentInputError(f"The {profile.title} agent does not take data.")
    if data and len(data) > profile.max_data_chars:
        raise AgentInputError(
            f"Data is limited to {profile.max_data_chars:,} characters for this agent."
        )
    if profile.name == "analyst" and not (data and data.strip()):
        raise AgentInputError("Paste CSV data for the Data Analyst.")


def _reserve(user: str, weight: int) -> None:
    """Enforce one active run per user, a daily quota, and the shared pool."""
    global _units_in_use
    if user in _active_users:
        raise AgentBusyError("You already have a run in progress.")
    today = date.today()
    day, count = _daily_runs.get(user, (today, 0))
    if day != today:
        count = 0
    if count + weight > DAILY_RUNS_PER_USER:
        raise AgentBusyError(f"Daily limit of {DAILY_RUNS_PER_USER} run units reached.")
    if _units_in_use + weight > MAX_CONCURRENT_UNITS:
        raise AgentBusyError("All agent slots are busy. Try again shortly.")
    _daily_runs[user] = (today, count + weight)
    _active_users.add(user)
    _units_in_use += weight


def _release(user: str, weight: int) -> None:
    global _units_in_use
    _active_users.discard(user)
    _units_in_use -= weight


async def run_agent_workflow(
    task: str,
    user: str = "anonymous",
    agent: str = DEFAULT_AGENT,
    data: str | None = None,
) -> AgentRunResult:
    """Run an agent and write one 'agent_run' log line, whatever happens."""
    run: dict = {
        "run_id": uuid4().hex[:12],
        "user": user,
        "agent": agent,
        "task": task[:200],
        "sandbox_id": None,
    }
    started = time.monotonic()
    outcome = "error"
    weight = 0
    try:
        try:
            profile = get_profile(agent)
            validate_input(profile, data)
            run["tier"] = profile.tier
            _reserve(user, profile.weight)
            weight = profile.weight
        except (AgentBusyError, AgentInputError) as exc:
            outcome = "busy" if isinstance(exc, AgentBusyError) else "rejected"
            run["detail"] = str(exc)
            raise
        result = await _run(profile, task, data, run)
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
        if weight:
            _release(user, weight)
        run.update(_cost(run))
        run["outcome"] = outcome
        run["duration_s"] = round(time.monotonic() - started, 1)
        # extra= fields become filterable customDimensions in Application Insights.
        logger.info(
            "agent_run %s",
            json.dumps(run),
            extra={
                k: json.dumps(v) if isinstance(v, (list, dict)) else v
                for k, v in run.items()
                if v is not None
            },
        )


def _cost(run: dict) -> dict:
    """Estimated USD cost of a run: OpenAI tokens plus each sandbox's lifetime."""
    openai_usd = (
        run.get("tokens_prompt", 0) * OPENAI_INPUT_USD_PER_M
        + run.get("tokens_completion", 0) * OPENAI_OUTPUT_USD_PER_M
    ) / 1_000_000
    sandbox_usd = sum(
        s["seconds"]
        * (s["cpu_cores"] * SANDBOX_VCPU_USD_PER_S + s["memory_gib"] * SANDBOX_GIB_USD_PER_S)
        for s in run.get("sandboxes", [])
    )
    return {
        "openai_usd": round(openai_usd, 6),
        "sandbox_usd": round(sandbox_usd, 6),
        "cost_usd": round(openai_usd + sandbox_usd, 6),
    }


class _Sandboxes:
    """Creates sandboxes for one run and deletes all of them at the end."""

    def __init__(self, client, run: dict) -> None:
        self.client = client
        self.run = run
        self.live: list[tuple[SandboxSpec, object, float]] = []

    async def create(self, spec: SandboxSpec):
        created_at = time.monotonic()
        poller = await self.client.begin_create_sandbox(
            disk="python-3.12",
            cpu=spec.cpu,
            memory=spec.memory,
            auto_suspend_seconds=60,
            egress_policy=EGRESS_POLICIES[spec.egress](),
            labels={**SANDBOX_LABEL, "run": self.run["run_id"], "role": spec.role},
            polling_timeout=60,
        )
        sandbox = await poller.result()
        self.live.append((spec, sandbox, created_at))
        return sandbox

    async def create_all(self, specs: tuple[SandboxSpec, ...]) -> list:
        results = await asyncio.gather(*(self.create(s) for s in specs), return_exceptions=True)
        for item in results:
            if isinstance(item, BaseException):
                raise item
        ids = [sandbox.sandbox_id for sandbox in results]
        self.run["sandbox_id"] = ids[0]
        self.run["sandbox_ids"] = ids
        return results

    async def delete_all(self) -> None:
        records = self.run.setdefault("sandboxes", [])
        for spec, sandbox, created_at in self.live:
            try:
                await sandbox.delete()
            except Exception:
                logger.exception("Could not delete sandbox %s", sandbox.sandbox_id)
            # Billed lifetime: from the create request until deletion.
            records.append(
                {
                    "role": spec.role,
                    "cpu_cores": spec.cpu_cores,
                    "memory_gib": spec.memory_gib,
                    "seconds": round(time.monotonic() - created_at, 1),
                }
            )
        self.run["sandbox_seconds"] = round(sum(r["seconds"] for r in records), 1)


def _add_usage(total: dict[str, int], usage: dict) -> None:
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        total[key] = total.get(key, 0) + int(usage.get(key, 0))


async def _upload_agent(sandbox) -> None:
    script = files("sandbox_aca").joinpath("sandbox_agent.py").read_text(encoding="utf-8")
    await sandbox.write_file("/tmp/agent.py", script)


async def _agent_step(sandbox, request: dict, run: dict) -> dict:
    """Run one agent mode in an 'openai-only' sandbox and parse its JSON output."""
    await sandbox.write_file("/tmp/task.json", json.dumps(request))
    execution = await sandbox.exec(AGENT_COMMAND)
    if execution.exit_code != 0:
        run["detail"] = (execution.stderr or "").strip()[-300:]
        raise AgentWorkflowError("The sandbox agent failed. Check the server logs.")
    try:
        output = json.loads(execution.stdout)
        if not isinstance(output, dict):
            raise ValueError
    except ValueError as exc:
        run["detail"] = "invalid output"
        raise AgentWorkflowError("The sandbox agent returned invalid output.") from exc
    return output


async def _run(profile: AgentProfile, task: str, data: str | None, run: dict) -> AgentRunResult:
    base = {
        "task": task,
        "model": _setting("OPENAI_MODEL", "gpt-4.1-mini"),
        "max_total_tokens": profile.max_total_tokens,
    }
    async with _group_client() as client:
        sandboxes = _Sandboxes(client, run)
        try:
            created = await sandboxes.create_all(profile.sandboxes)
            async with asyncio.timeout(profile.timeout_seconds):
                if profile.name == "analyst":
                    result = await _run_analyst(created[0], created[1], profile, base, data or "", run)
                else:
                    await _upload_agent(created[0])
                    output = await _agent_step(
                        created[0], {**base, "mode": profile.name, "data": data}, run
                    )
                    try:
                        result = AgentRunResult.model_validate(output)
                    except ValidationError as exc:
                        run["detail"] = "invalid output"
                        raise AgentWorkflowError(
                            "The sandbox agent returned invalid output."
                        ) from exc
        except TimeoutError as exc:
            run["detail"] = "timeout"
            raise AgentWorkflowError(
                f"The {profile.title} agent exceeded {profile.timeout_seconds} seconds."
            ) from exc
        finally:
            await sandboxes.delete_all()

    result.agent = profile.name
    result.sandbox_id = run["sandbox_id"]
    result.sandbox_ids = run["sandbox_ids"]
    return result


def _csv_preview(data: str) -> str:
    lines = data.strip().splitlines()
    head = [line[:300] for line in lines[:PREVIEW_LINES]]
    return "\n".join(head) + f"\n... ({max(len(lines) - 1, 0)} data rows in total)"


def _clip(text: str | None, limit: int = MAX_OUTPUT_CHARS) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + "\n... (output truncated)"


async def _run_analyst(
    orchestrator, executor, profile: AgentProfile, base: dict, data: str, run: dict
) -> AgentRunResult:
    """Model writes code (orchestrator) -> code runs (no-network executor) -> model explains.

    The two sandboxes never talk to each other: only the code goes in and only
    the clipped output comes out, through this function.
    """
    executor_spec = profile.sandboxes[1]
    usage: dict[str, int] = {}
    request = {**base, "preview": _csv_preview(data)}

    await _upload_agent(orchestrator)
    await executor.write_file("/tmp/data.csv", data)

    output = await _agent_step(orchestrator, {**request, "mode": "analyst_code"}, run)
    _add_usage(usage, output.get("usage", {}))
    code = str(output.get("code", ""))

    results: list[StepResult] = []
    succeeded, program_output = False, ""
    for attempt in range(1, MAX_CODE_ATTEMPTS + 1):
        run["code_attempts"] = attempt
        await executor.write_file("/tmp/analysis.py", code)
        execution = await executor.exec(executor_command(executor_spec), working_directory="/tmp")
        succeeded = execution.exit_code == 0
        if succeeded:
            program_output = _clip(execution.stdout)
        elif execution.exit_code in (124, 137):
            program_output = f"Timed out after {CODE_TIMEOUT_SECONDS} seconds."
        else:
            program_output = _clip(execution.stderr, 2000) or f"Exit code {execution.exit_code}."
        results.append(StepResult(step=f"Program (attempt {attempt})", output=code))
        results.append(
            StepResult(
                step=f"{'Output' if succeeded else 'Error'} (attempt {attempt})",
                output=program_output,
            )
        )
        if succeeded or attempt == MAX_CODE_ATTEMPTS:
            break
        output = await _agent_step(
            orchestrator,
            {
                **request,
                "mode": "analyst_fix",
                "code": code,
                "error": program_output,
                "tokens_used": usage.get("total_tokens", 0),
            },
            run,
        )
        _add_usage(usage, output.get("usage", {}))
        code = str(output.get("code", ""))

    output = await _agent_step(
        orchestrator,
        {
            **base,
            "mode": "analyst_report",
            "code": code,
            "succeeded": succeeded,
            "output": program_output,
            "tokens_used": usage.get("total_tokens", 0),
        },
        run,
    )
    _add_usage(usage, output.get("usage", {}))
    return AgentRunResult(
        plan=[
            "Write a Python program for the question",
            "Run it in the no-network executor sandbox (fix and retry on error)",
            "Explain the output",
        ],
        results=results,
        review=str(output.get("review", "")),
        usage=usage,
    )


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
