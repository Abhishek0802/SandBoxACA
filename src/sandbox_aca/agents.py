"""Agent catalogue: what each agent does, its sandbox size, and its security policy.

Sizes come from measurement, not guesswork: the LLM-only agents spend almost
all their time waiting on OpenAI (a 6-call Planner run used 0.07 s of CPU and
28 MB of memory), so they get small sandboxes. Only the Data Analyst runs real
computation, and it runs that computation in a separate, larger sandbox that
has no network at all.

Security policies:
- "openai-only": egress is denied except api.openai.com; the egress proxy adds
  the key (from the Sandbox Group secret store) only to
  POST /v1/chat/completions. Used by every sandbox that calls the model.
- "no-network": egress is denied to every host and no secret is referenced.
  Used for the sandbox that runs model-generated code, so that code can
  neither leak data nor spend OpenAI tokens.
"""

from dataclasses import dataclass
from typing import Literal

AgentName = Literal["summarizer", "planner", "analyst"]
EgressMode = Literal["openai-only", "no-network"]


@dataclass(frozen=True)
class SandboxSpec:
    role: str
    cpu_cores: float
    memory_gib: float
    egress: EgressMode

    @property
    def cpu(self) -> str:
        return f"{round(self.cpu_cores * 1000)}m"

    @property
    def memory(self) -> str:
        return f"{round(self.memory_gib * 1024)}Mi"


@dataclass(frozen=True)
class AgentProfile:
    name: AgentName
    title: str
    tier: Literal["simple", "medium", "complex"]
    description: str
    sandboxes: tuple[SandboxSpec, ...]
    timeout_seconds: int
    max_total_tokens: int
    # Units taken from the shared concurrency pool and the user's daily quota.
    weight: int
    # Largest optional "data" input accepted (0 = the agent takes no data).
    max_data_chars: int
    security: tuple[str, ...]

    def public(self) -> dict:
        """What the UI may show: no secrets, only limits and policies."""
        return {
            "name": self.name,
            "title": self.title,
            "tier": self.tier,
            "description": self.description,
            "timeout_seconds": self.timeout_seconds,
            "max_total_tokens": self.max_total_tokens,
            "weight": self.weight,
            "accepts_data": self.max_data_chars > 0,
            "max_data_chars": self.max_data_chars,
            "sandboxes": [
                {
                    "role": s.role,
                    "cpu_cores": s.cpu_cores,
                    "memory_gib": s.memory_gib,
                    "egress": s.egress,
                }
                for s in self.sandboxes
            ],
            "security": list(self.security),
        }


_COMMON_SECURITY = (
    "Fresh sandbox per run, deleted afterwards (stale ones swept after 10 minutes).",
    "Runs as the unprivileged 'nobody' user; nothing is mounted.",
    "OpenAI key never enters the sandbox: the egress proxy adds it only to "
    "POST /v1/chat/completions on api.openai.com; all other egress is denied.",
)

AGENTS: dict[str, AgentProfile] = {
    "summarizer": AgentProfile(
        name="summarizer",
        title="Summarizer",
        tier="simple",
        description="One model call: summarizes pasted text (or the task itself) "
        "into a short summary and key points.",
        sandboxes=(SandboxSpec("agent", 0.25, 0.5, "openai-only"),),
        timeout_seconds=45,
        max_total_tokens=5000,
        weight=1,
        max_data_chars=12_000,
        security=_COMMON_SECURITY,
    ),
    "planner": AgentProfile(
        name="planner",
        title="Planner → Worker → Reviewer",
        tier="medium",
        description="Breaks the task into 1-4 steps, works through each step, "
        "then reviews the result (3-6 model calls).",
        sandboxes=(SandboxSpec("agent", 0.5, 1.0, "openai-only"),),
        timeout_seconds=90,
        max_total_tokens=8000,
        weight=1,
        max_data_chars=0,
        security=_COMMON_SECURITY,
    ),
    "analyst": AgentProfile(
        name="analyst",
        title="Data Analyst (writes and runs code)",
        tier="complex",
        description="Writes a Python program to answer a question about pasted "
        "CSV data, runs it in an isolated no-network sandbox, fixes it if it "
        "fails (up to 2 retries), and explains the result.",
        sandboxes=(
            SandboxSpec("orchestrator", 0.25, 0.5, "openai-only"),
            SandboxSpec("executor", 1.0, 2.0, "no-network"),
        ),
        timeout_seconds=240,
        max_total_tokens=20_000,
        weight=2,
        max_data_chars=200_000,
        security=_COMMON_SECURITY
        + (
            "Model-generated code runs only in a separate executor sandbox with "
            "NO network access and no secrets, so it cannot exfiltrate data or "
            "use the OpenAI key.",
            "Generated code is limited to 60 s, 64 processes, 64 open files, "
            "10 MB per written file, and 75% of the executor's memory.",
            "The two sandboxes never talk to each other; the web app copies only "
            "the code in and the (truncated) output out.",
        ),
    ),
}

DEFAULT_AGENT: AgentName = "planner"
