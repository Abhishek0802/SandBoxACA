# Sandbox ACA Agent Demo

A FastAPI web app on Azure Container Apps that runs a Planner → Worker →
Reviewer agent **inside an Azure Container Apps Sandbox**. Users sign in with
Microsoft Entra ID.

## How the OpenAI key is protected

The key is stored once in the **Sandbox Group secret store**. Nothing else
holds it:

- The web app has no OpenAI key and does not call OpenAI.
- Its managed identity has a custom role that can create, run, and delete
  sandboxes but **cannot read Sandbox Group secrets**.
- Each sandbox denies all outbound traffic except `api.openai.com`. The egress
  proxy adds the `Authorization` header from the secret on the way out, so code
  inside the sandbox never sees the key.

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
