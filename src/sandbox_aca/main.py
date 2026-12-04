import sandbox_aca.telemetry  # noqa: F401  (must be imported before FastAPI)

import logging
import os
from pathlib import Path

from azure.core.exceptions import AzureError
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field
from starlette.middleware.sessions import SessionMiddleware

from sandbox_aca.auth import (
    auth_disabled,
    configure_auth,
    current_user,
    require_user,
    router as auth_router,
)
from sandbox_aca.workflow import (
    AgentBusyError,
    AgentConfigurationError,
    AgentRunResult,
    AgentWorkflowError,
    run_agent_workflow,
)

logger = logging.getLogger(__name__)

configure_auth()
session_secret = os.getenv("SESSION_SECRET", "")
if not session_secret:
    if not auth_disabled():
        raise RuntimeError("Set SESSION_SECRET, or AUTH_DISABLED=true for local development.")
    session_secret = "local-development-only"

app = FastAPI(title="Sandbox ACA Agent Demo")
app.add_middleware(
    SessionMiddleware,
    secret_key=session_secret,
    https_only=not auth_disabled(),
    same_site="lax",
    max_age=8 * 3600,
)
app.include_router(auth_router)
INDEX_FILE = Path(__file__).parent / "static" / "index.html"


class AgentRunRequest(BaseModel):
    task: str = Field(min_length=10, max_length=2000)


@app.get("/", include_in_schema=False)
async def index(request: Request):
    if current_user(request) is None:
        return RedirectResponse("/login")
    return FileResponse(INDEX_FILE)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/agents/run", response_model=AgentRunResult)
async def run_agents(
    request: AgentRunRequest, user: dict = Depends(require_user)
) -> AgentRunResult:
    try:
        return await run_agent_workflow(
            request.task, user=user.get("email") or user.get("name", "unknown")
        )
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
