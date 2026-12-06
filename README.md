# Sandbox ACA Agent Demo

A FastAPI web app on Azure Container Apps that runs AI agents **inside Azure
Container Apps Sandboxes**, each sized for its workload. Users sign in with
Microsoft Entra ID.

## Agents and sandbox sizes

Defined in `src/sandbox_aca/agents.py`. Sizes are based on measurement: the
LLM-only agents mostly wait on OpenAI (a 6-call Planner run used 0.07 s of CPU
and 28 MB of memory), so only the agent that runs real code gets a large
sandbox.

| Agent | Tier | Sandbox(es) | Time / tokens | Run units |
|---|---|---|---|---|
| Summarizer (1 model call) | simple | 0.25 vCPU, 0.5 GiB, openai-only | 45 s / 5,000 | 1 |
| Planner → Worker → Reviewer (3-6 calls) | medium | 0.5 vCPU, 1 GiB, openai-only | 90 s / 8,000 | 1 |
| Data Analyst (writes and runs Python on CSV data) | complex | orchestrator 0.25 vCPU, 0.5 GiB, openai-only **+** executor 1 vCPU, 2 GiB, **no-network** | 240 s / 20,000 | 2 |

**Security policies**
- `openai-only`: deny all egress except `api.openai.com`; the egress proxy adds
  the key only to `POST /v1/chat/completions`.
- `no-network`: deny all egress, no secrets referenced. The Data Analyst's
  model-generated code runs only here, as `nobody`, under `prlimit` (memory
  75% of the sandbox, 64 processes, 64 open files, 10 MB per file) and a
  60-second `timeout`, with up to 3 attempts. The web app copies the code in
  and the clipped output (6,000 characters) out; the two sandboxes never talk
  to each other, so generated code cannot leak data or use the OpenAI key.

To change a size, edit the agent's `SandboxSpec` in `agents.py`. Check that the
Sandbox service accepts the CPU/memory pair (0.25 vCPU / 0.5 GiB is the
smallest Container Apps size).

## Security controls

**OpenAI key**
- Stored once in the **Sandbox Group secret store**. The web app has no key and
  does not call OpenAI; its managed identity has a custom role that can run
  sandboxes but **cannot read secrets**.
- Each sandbox denies all outbound traffic except `api.openai.com`. The egress
  proxy adds the `Authorization` header **only to `POST /v1/chat/completions`**;
  other OpenAI APIs (files, fine-tuning, models) receive no key.

**Sandbox**
- A new sandbox per run, deleted afterwards; a background sweep deletes any
  sandbox labelled `app=sandbox-aca` older than 10 minutes.
- Agents run as `nobody` (not root), with the CPU, memory, time, and token
  limits of their profile (table above).
- Nothing is mounted; only `agent.py` and `task.json` are uploaded (plus
  `data.csv` and the generated `analysis.py` to the analyst's executor).

**Web app**
- Microsoft Entra sign-in; **assignment required**, so only users assigned to
  the `sandbox-aca-web` enterprise app can sign in.
- Per-user limits: one run at a time and `DAILY_RUNS_PER_USER` (default 20)
  run units per day; at most 3 units running at once overall. A Data Analyst
  run counts as 2 units.
- Input is checked against the chosen agent before any sandbox is created
  (Summarizer text up to 12,000 characters, analyst CSV up to 200,000).
- API docs (`/docs`, `/openapi.json`) disabled; strict Content-Security-Policy,
  HSTS, and frame blocking.
- One `agent_run` audit record per run, including user and token usage.

**Recommended on the OpenAI side:** use a project key with *Restricted*
permissions (chat completions only), allow only the model you use, and set a
budget alert.

To give someone access: Entra admin center → Enterprise applications →
`sandbox-aca-web` → Users and groups → Add user/group.

```
Browser ──sign-in──▶ Web app (no key)
                       │ create sandbox, upload agent, run, delete
                       ▼
                     Sandbox: sandbox_agent.py ──▶ egress proxy ──(+Authorization)──▶ api.openai.com
                              (all other traffic denied)
```

## Layout

```
src/sandbox_aca/main.py           FastAPI app: /, /health, /api/agents, /api/agents/run
src/sandbox_aca/agents.py         Agent catalogue: sizes, limits, security policies
src/sandbox_aca/auth.py           Entra ID sign-in (/login, /auth/callback, /logout)
src/sandbox_aca/workflow.py       Creates sandboxes and egress policies, runs the agents
src/sandbox_aca/sandbox_agent.py  Agent modes; runs inside the sandbox (stdlib only)
scripts/set_openai_secret.py      One-time: store the OpenAI key in the Sandbox Group
infra/main.bicep                  Azure resources
monitoring/agent_runs.kql         Application Insights queries for agent runs
```

## Set or rotate the OpenAI key

Run as an admin with **Container Apps SandboxGroup Data Owner** on the group:

```bash
az login
python scripts/set_openai_secret.py   # reads OPENAI_API_KEY and AZURE_* from .env
```

## Run locally

```bash
python3 -m venv .venv && source .venv/bin/activate
python -m pip install -e ".[test]"
cp .env.example .env   # fill in AZURE_*; AUTH_DISABLED=true skips sign-in locally
uvicorn sandbox_aca.main:app --app-dir src --reload
```

Your `az login` identity needs a role on the Sandbox Group that can create
sandboxes.

## Deploy

`infra/main.bicep` creates Log Analytics, an Express Container Apps
environment, the Sandbox Group, a user-assigned identity (AcrPull + the
no-secrets sandbox role), and the Container App. It expects an existing Azure
Container Registry.

Express environments do not support Container Apps built-in authentication, so
sign-in is implemented in the app. Create an Entra app registration with the
redirect URI `https://<app-fqdn>/auth/callback`, then create
`.azure/secure.parameters.json` (git-ignored) with `entraClientId`,
`entraClientSecret`, and a random `sessionSecret`.

```bash
TAG=$(date +%Y%m%d%H%M)
az acr build --registry <acr-name> --image sandbox-aca:$TAG .
az deployment group create -g <resource-group> --template-file infra/main.bicep \
  --parameters @.azure/main.parameters.json @.azure/secure.parameters.json \
  containerImage=<acr-name>.azurecr.io/sandbox-aca:$TAG
python scripts/set_openai_secret.py
```

For a brand-new deployment, use `.azure/bootstrap.parameters.json` (public
placeholder image) first so the AcrPull role can propagate. The app runs as
one replica because its three-run limit is enforced in-process.

## Monitoring and run history

The app sends telemetry to the **`sandbox-aca-web-insights`** Application
Insights resource (workspace-based, stored in `sandbox-aca-web-logs`):
requests, calls to the Sandbox API (dependencies), exceptions, live metrics,
and one `agent_run` trace per run. Code inside the sandbox is not traced; it
can only reach api.openai.com.

Each sandbox is deleted after its run, so the Sandbox Group only lists live
sandboxes. For run history, open the Application Insights resource →
**Logs** and run:

```kusto
traces
| where message startswith "agent_run "
| project timestamp,
          user = tostring(customDimensions.user),
          outcome = tostring(customDimensions.outcome),
          duration_s = todouble(customDimensions.duration_s),
          agent = tostring(customDimensions.agent),
          cost_usd = todouble(customDimensions.cost_usd),
          sandbox_id = tostring(customDimensions.sandbox_id),
          task = tostring(customDimensions.task),
          detail = tostring(customDimensions.detail)
| order by timestamp desc
```

Telemetry can take a few minutes to appear.

More queries are in `monitoring/agent_runs.kql`: run history, a summary per
agent, the sandbox size each agent ran with, time and cost per sandbox, and
failures. Paste one query at a time into Logs.

## Test

```bash
python -m pytest
```
