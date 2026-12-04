"""Microsoft Entra ID sign-in (OpenID Connect) for the web app.

Express Container Apps environments do not support built-in authentication,
so the app signs users in itself. Only accounts in ENTRA_TENANT_ID can sign in.
Set AUTH_DISABLED=true to skip sign-in for local development only.
"""

import os

from authlib.integrations.starlette_client import OAuth, OAuthError
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

router = APIRouter()
oauth = OAuth()


def auth_disabled() -> bool:
    return os.getenv("AUTH_DISABLED", "").lower() == "true"


def configure_auth() -> None:
    if auth_disabled():
        return
    tenant = os.environ["ENTRA_TENANT_ID"]
    oauth.register(
        "entra",
        client_id=os.environ["ENTRA_CLIENT_ID"],
        client_secret=os.environ["ENTRA_CLIENT_SECRET"],
        server_metadata_url=(
            f"https://login.microsoftonline.com/{tenant}/v2.0/.well-known/openid-configuration"
        ),
        client_kwargs={"scope": "openid profile email"},
    )


def current_user(request: Request) -> dict | None:
    if auth_disabled():
        return {"name": "local developer"}
    return request.session.get("user")


def require_user(request: Request) -> dict:
    """FastAPI dependency for API routes: 401 unless signed in."""
    user = current_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="Sign in first.")
    return user


@router.get("/login", include_in_schema=False)
async def login(request: Request):
    return await oauth.entra.authorize_redirect(
        request, request.url_for("auth_callback")
    )


@router.get("/auth/callback", include_in_schema=False)
async def auth_callback(request: Request):
    try:
        token = await oauth.entra.authorize_access_token(request)
    except OAuthError as exc:
        raise HTTPException(status_code=401, detail="Sign-in failed.") from exc
    claims = token["userinfo"]
    request.session["user"] = {
        "name": claims.get("name") or claims.get("preferred_username", "user"),
        "email": claims.get("preferred_username") or claims.get("email", ""),
    }
    return RedirectResponse("/")


@router.get("/logout", include_in_schema=False)
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login" if not auth_disabled() else "/")
