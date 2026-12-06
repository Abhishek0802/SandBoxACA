import sandbox_aca.telemetry  # noqa: F401  (must be imported before FastAPI)

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from azure.core.exceptions import AzureError
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.sessions import SessionMiddleware

from sandbox_aca.auth import (
    auth_disabled,
    configure_auth,
    current_user,
    require_user,
    router as auth_router,
)
from sandbox_aca.agents import AGENTS, DEFAULT_AGENT, AgentName
from sandbox_aca.workflow import (
    AgentBusyError,
    AgentConfigurationError,
    AgentInputError,
    AgentRunResult,
    AgentWorkflowError,
    run_agent_workflow,
    sweep_stale_sandboxes_forever,
)

logger = logging.getLogger(__name__)

configure_auth()
session_secret = os.getenv("SESSION_SECRET", "")
if not session_secret:
    if not auth_disabled():
        raise RuntimeError("Set SESSION_SECRET, or AUTH_DISABLED=true for local development.")
    session_secret = "local-development-only"

STATIC_DIR = Path(__file__).parent / "static"
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'self'"
    ),
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Safety net: delete sandboxes left behind by crashed or failed runs.
    sweeper = None
    if os.getenv("AZURE_SANDBOX_GROUP"):
        sweeper = asyncio.create_task(sweep_stale_sandboxes_forever())
    yield
    if sweeper:
        sweeper.cancel()


# API docs are disabled so the schema is not public.
app = FastAPI(
    title="Sandbox ACA Agent Demo",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.update(SECURITY_HEADERS)
    return response


app.add_middleware(
    SessionMiddleware,
    secret_key=session_secret,
    https_only=not auth_disabled(),
    same_site="lax",
    max_age=8 * 3600,
)
app.include_router(auth_router)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
INDEX_FILE = STATIC_DIR / "index.html"


class AgentRunRequest(BaseModel):
    task: str = Field(min_length=10, max_length=2000)
    agent: AgentName = DEFAULT_AGENT
    # Optional input such as text to summarize or CSV data; each agent has its
    # own, smaller limit (agents.py), checked before any sandbox is created.
    data: str | None = Field(default=None, max_length=200_000)


@app.get("/", include_in_schema=False)
async def index(request: Request):
    if current_user(request) is None:
        return RedirectResponse("/login")
    return FileResponse(INDEX_FILE)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/agents")
async def list_agents(user: dict = Depends(require_user)) -> list[dict]:
    """Each agent's tier, sandbox sizes, limits, and security policy."""
    return [profile.public() for profile in AGENTS.values()]


@app.post("/api/agents/run", response_model=AgentRunResult)
async def run_agents(
    request: AgentRunRequest, user: dict = Depends(require_user)
) -> AgentRunResult:
    try:
        return await run_agent_workflow(
            request.task,
            user=user.get("email") or user.get("name", "unknown"),
            agent=request.agent,
            data=request.data,
        )
    except AgentInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AgentBusyError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except AgentConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except AgentWorkflowError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except AzureError as exc:
        logger.exception("Azure sandbox request failed")
        raise HTTPException(
            status_code=502, detail="The sandbox service failed. Check the server logs."
        ) from exc
