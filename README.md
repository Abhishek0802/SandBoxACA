# Sandbox ACA Agent Demo

A FastAPI web app on Azure Container Apps that runs a Planner → Worker →
Reviewer agent **inside an Azure Container Apps Sandbox**. Users sign in with
Microsoft Entra ID.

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
- The agent runs as `nobody` (not root), with 0.5 CPU, 1 GiB memory, a
  90-second limit, and an 8,000-token budget per run.
- Nothing is mounted; only `agent.py` and `task.json` are uploaded.

**Web app**
- Microsoft Entra sign-in; **assignment required**, so only users assigned to
  the `sandbox-aca-web` enterprise app can sign in.
- Per-user limits: one run at a time and `DAILY_RUNS_PER_USER` (default 20)
  runs per day; at most 3 runs at once overall.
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
src/sandbox_aca/main.py           FastAPI app: /, /health, /api/agents/run
src/sandbox_aca/auth.py           Entra ID sign-in (/login, /auth/callback, /logout)
src/sandbox_aca/workflow.py       Creates the sandbox, egress policy, runs the agent
src/sandbox_aca/sandbox_agent.py  The agent; runs inside the sandbox (stdlib only)
scripts/set_openai_secret.py      One-time: store the OpenAI key in the Sandbox Group
infra/main.bicep                  Azure resources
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
          sandbox_id = tostring(customDimensions.sandbox_id),
          task = tostring(customDimensions.task),
          detail = tostring(customDimensions.detail)
| order by timestamp desc
```

Telemetry can take a few minutes to appear.

## Test

```bash
python -m pytest
```
