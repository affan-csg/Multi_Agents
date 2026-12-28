"""Single-port composition layer.

Mounts the Research Agent's app (csg.api:app) at /research and the Outreach
Agent's app (outreach.api:app) at /outreach onto one FastAPI instance, so
both run under one uvicorn process/port instead of two. This file is pure
composition/port-routing -- no business logic, no route handlers, no model
changes. Both agents' code, databases, and API behavior are otherwise
untouched; each database uses its own scoped environment variables.

Why this file has to run before either agent is imported
----------------------------------------------------------
Both `csg.config` and `outreach.config` call `load_dotenv(PROJECT_ROOT/.env)`
at import time, into the same process-wide `os.environ`. The two projects'
`.env` files hold different Supabase projects, and merging their databases
is explicitly out of scope. So this module:

1. Reads each agent's own `.env` file itself (via `dotenv_values`, which
    does NOT touch `os.environ`) and publishes the already-scoped
    `RESEARCH_SUPABASE_*` / `OUTREACH_SUPABASE_*` values. Render can provide
    all four variables directly in the process environment, which take
    precedence over these files.
2. Points each agent's cross-agent HTTP base (`OUTREACH_API_BASE` read by
   Research, `RESEARCH_API_BASE` read by Outreach) at this same server's own
   prefixed paths, so the existing hand-off code (discover.py's
   _handoff_to_outreach, outreach's research_client.py) keeps working
   without any code change -- only the URL it was already configured with
   changes.
3. Does this before `csg.api` / `outreach.api` are imported, because each
   module's own `load_dotenv()` call (inside csg.config / outreach.config)
   runs at *their* import time and must see the final values already in
   `os.environ` -- python-dotenv defaults to not overriding a var that's
   already set, so setting these first is what makes them stick.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import AsyncIterator
from urllib.parse import parse_qs

from dotenv import dotenv_values
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

logger = logging.getLogger("csg_server")

SERVER_ROOT = Path(__file__).resolve().parent
REPO_ROOT = SERVER_ROOT.parent
SERVER_ENV = SERVER_ROOT / ".env"
RESEARCH_ENV = REPO_ROOT / "Research_Agent" / ".env"
OUTREACH_ENV = REPO_ROOT / "Outreach_Agent" / ".env"

# Keys both agents may independently set that are meant to be the same value
# (shared LLM providers) -- not a hard error if they differ (each project's
# .env is free to use its own key), just something worth a heads-up since a
# silent split is easy to miss.
_SHARED_KEY_NAMES = (
    "GEMINI_API_KEY", "GEMINI_API_KEY_2", "GEMINI_API_KEY_3",
    "ANTHROPIC_API_KEY", "GROQ_API_KEY", "TAVILY_API_KEY",
)


def _configure_env() -> None:
    """Set the scoped Supabase vars and prefixed cross-agent API bases in
    os.environ, before either agent package is imported. Idempotent, and
    never overrides a value the environment already had (matches
    python-dotenv's own default override=False behavior, so an operator who
    sets these directly, e.g. in a container, is always respected)."""
    server_env = dotenv_values(SERVER_ENV) if SERVER_ENV.exists() else {}
    research_env = dotenv_values(RESEARCH_ENV) if RESEARCH_ENV.exists() else {}
    outreach_env = dotenv_values(OUTREACH_ENV) if OUTREACH_ENV.exists() else {}

    for key, value in server_env.items():
        _set_default(key, value)

    _set_default("RESEARCH_SUPABASE_URL", research_env.get("RESEARCH_SUPABASE_URL"))
    _set_default("RESEARCH_SUPABASE_SERVICE_KEY", research_env.get("RESEARCH_SUPABASE_SERVICE_KEY"))
    _set_default("OUTREACH_SUPABASE_URL", outreach_env.get("OUTREACH_SUPABASE_URL"))
    _set_default("OUTREACH_SUPABASE_SERVICE_KEY", outreach_env.get("OUTREACH_SUPABASE_SERVICE_KEY"))

    # Also republish each agent's own other .env values (Gemini/Anthropic/
    # SMTP/etc keys) into os.environ so this single process has everything
    # both agents need -- load_dotenv(override=False) inside each agent's
    # config module would otherwise see an *empty* environment for anything
    # not already set here (there is no longer a per-agent process whose own
    # .env load would supply them).
    for env in (research_env, outreach_env):
        for key, value in env.items():
            _set_default(key, value)

    for key in _SHARED_KEY_NAMES:
        r_val, o_val = research_env.get(key), outreach_env.get(key)
        if r_val and o_val and r_val != o_val:
            logger.warning(
                "Server: %s differs between Research_Agent/.env and Outreach_Agent/.env "
                "-- the single server process uses whichever one os.environ resolves "
                "first; if that matters, set them to the same value.",
                key,
            )

    self_base = os.environ.get("CSG_API_BASE", "http://127.0.0.1:8000").rstrip("/")
    # Research -> Outreach hand-off stays opt-in: only point it at this
    # server if Research's own .env (or the real environment) had it
    # configured at all -- an unset OUTREACH_API_BASE must keep meaning
    # "hand-off disabled", exactly as it does standalone.
    if os.environ.get("OUTREACH_API_BASE") or research_env.get("OUTREACH_API_BASE"):
        os.environ["OUTREACH_API_BASE"] = f"{self_base}/outreach"
    # Outreach -> Research is required for everything (not opt-in), same as
    # standalone, just pointed at this server's own prefix instead of :8000.
    os.environ["RESEARCH_API_BASE"] = f"{self_base}/research"


def _set_default(key: str, value: str | None) -> None:
    if value and key not in os.environ:
        os.environ[key] = value


_configure_env()

# Imported only after _configure_env() has set the scoped/prefixed vars --
# each module's own load_dotenv() call happens at this import.
from csg.api import app as research_app  # noqa: E402
from outreach.api import app as outreach_app  # noqa: E402
from outreach.automation import loop as automation_loop  # noqa: E402
from outreach.automation import runner as automation_runner  # noqa: E402
from outreach.calendly.routes import calendly_webhook  # noqa: E402


@asynccontextmanager
async def _lifespan(_: FastAPI) -> AsyncIterator[None]:
    """Runs both mounted apps' own lifespans. Required: each one's lifespan
    is what captures its `_MAIN_LOOP` (used by every background job and
    WebSocket progress publish) -- a Mount does NOT run a sub-app's lifespan
    on its own, only the top-level app's is invoked by the server."""
    missing = [
        name for name in (
            "RESEARCH_SUPABASE_URL", "RESEARCH_SUPABASE_SERVICE_KEY",
            "OUTREACH_SUPABASE_URL", "OUTREACH_SUPABASE_SERVICE_KEY",
        )
        if not os.environ.get(name)
    ]
    if missing:
        raise RuntimeError(
            "Server: missing required env var(s): " + ", ".join(missing) +
            " -- check Research_Agent/.env and Outreach_Agent/.env (see .env.example in each)."
        )

    loop = __import__("asyncio").get_running_loop()
    # Two sub-apps now share one default executor for their sync DB-bound
    # route handlers and background jobs (each previously had its own, one
    # per process) -- doubled so total available worker-thread capacity is
    # unchanged from running them as two separate processes.
    default_workers = min(32, (os.cpu_count() or 1) + 4)
    loop.set_default_executor(ThreadPoolExecutor(max_workers=default_workers * 2))

    async with AsyncExitStack() as stack:
        await stack.enter_async_context(research_app.router.lifespan_context(research_app))
        await stack.enter_async_context(outreach_app.router.lifespan_context(outreach_app))

        # Automatic inbox/Calendly polling + follow-ups. OFF unless
        # AUTO_SYNC_ENABLED=true (the scheduler reads/writes the
        # automation_state table from Outreach schema.sql). All timers live in the database, so
        # restarting this process neither resets nor duplicates anything.
        scheduler = None
        stop = None
        if automation_runner.scheduler_enabled():
            import asyncio

            # Validate the packaged Outreach assets before starting the task.
            # A missing deployment asset must fail startup visibly, rather than
            # producing an endless stream of background iteration errors.
            from outreach.config import load_config

            scheduler_config = load_config()
            stop = asyncio.Event()
            scheduler = asyncio.create_task(automation_loop.run_forever(stop, config=scheduler_config))
        try:
            yield
        finally:
            if scheduler is not None and stop is not None:
                stop.set()
                scheduler.cancel()
                try:
                    await scheduler
                except BaseException:  # CancelledError on a clean shutdown
                    pass


# ---------------------------------------------------------------------------
# Dashboard password protection
# ---------------------------------------------------------------------------
# Password comes from the DASHBOARD_PASSWORD env var (never from code). The
# dashboard exchanges it at POST /auth/login for a stateless HMAC token, which
# it then sends as `Authorization: Bearer <token>` (HTTP) or `?token=` (WebSocket
# handshakes and plain download links, which can't set headers). Fail closed:
# with no DASHBOARD_PASSWORD configured every protected route returns 503.
_AUTH_PUBLIC_PATHS = {
    "/auth/login",
    # Cloud Run's front end intercepts the exact path /healthz and answers 404
    # before the request reaches the container, so the public probe is /livez.
    "/healthz",
    "/livez",
    "/outreach/automation/trigger",
    "/outreach/automation/send-scheduled",
    # Third-party webhook (Calendly can't send our token).
    "/calendly/webhook",
    "/outreach/calendly/webhook",
}


def _is_research_service_request(method: str, path: str) -> bool:
    if method == "POST" and path in {"/outreach/import", "/outreach/campaigns"}:
        return True
    if method == "GET" and path.startswith("/outreach/jobs/") and path.count("/") == 3:
        return True
    # The hand-off first asks which campaign the run already uses, and Tier C processing adds cards to it.
    if method == "GET" and path.startswith("/outreach/runs/") and path.endswith("/campaign") and path.count("/") == 4:
        return True
    if (method == "POST" and path.startswith("/outreach/campaigns/") and path.endswith("/prospects")
            and path.count("/") == 4):
        return True
    return (
        method == "DELETE"
        and path.startswith("/outreach/research/runs/")
        and path.count("/") == 4
    )


def _dashboard_password() -> str:
    return os.environ.get("DASHBOARD_PASSWORD", "")


def _auth_token(password: str) -> str:
    return hmac.new(password.encode(), b"csg-dashboard-session", hashlib.sha256).hexdigest()


def _configured_cors_origins() -> list[str]:
    return [
        origin.strip()
        for origin in os.environ.get(
            "CORS_ALLOWED_ORIGINS", "https://multi-agents-beta.vercel.app"
        ).split(",")
        if origin.strip()
    ]


class DashboardAuthMiddleware:
    """Pure-ASGI so it covers WebSockets as well as HTTP."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)

        path = scope.get("path", "")
        # CORS preflights carry no credentials by design.
        if path in _AUTH_PUBLIC_PATHS or (scope["type"] == "http" and scope["method"] == "OPTIONS"):
            return await self.app(scope, receive, send)

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        service_token = os.environ.get("RESEARCH_OUTREACH_SERVICE_TOKEN", "")
        supplied_service_token = headers.get("x-research-service-token", "")
        if (
            service_token
            and supplied_service_token
            and hmac.compare_digest(supplied_service_token, service_token)
            and _is_research_service_request(scope.get("method", ""), path)
        ):
            return await self.app(scope, receive, send)
        # The agents call each other over loopback HTTP (research <-> outreach
        # hand-off). Those server-side calls come from 127.0.0.1 and, unlike any
        # browser request, carry no Origin header.
        client_host = (scope.get("client") or ("", 0))[0]
        if client_host in ("127.0.0.1", "::1") and "origin" not in headers:
            return await self.app(scope, receive, send)

        password = _dashboard_password()
        if password:
            supplied = ""
            authz = headers.get("authorization", "")
            if authz.lower().startswith("bearer "):
                supplied = authz[7:].strip()
            if not supplied:
                query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
                supplied = (query.get("token") or [""])[0]
            if hmac.compare_digest(supplied, _auth_token(password)):
                return await self.app(scope, receive, send)
            status, detail = 401, "Unauthorized"
        else:
            status, detail = 503, "DASHBOARD_PASSWORD is not configured on the server"

        if scope["type"] == "websocket":
            await receive()  # websocket.connect
            await send({"type": "websocket.close", "code": 4401})
            return
        body = json.dumps({"detail": detail}).encode()
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
        })
        await send({"type": "http.response.body", "body": body})


app = FastAPI(title="CSG Agents API", lifespan=_lifespan)

# Added before CORS: the last-added middleware is outermost, so CORS wraps auth
# and 401 responses still carry CORS headers the browser can read.
app.add_middleware(DashboardAuthMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_configured_cors_origins(),
    allow_origin_regex=r"http://(localhost|127\.0\.0\.1):5\d{3}",
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept"],
)

app.mount("/research", research_app)
app.mount("/outreach", outreach_app)

# Root alias for the Calendly webhook -- delegates to the exact same handler
# outreach.calendly.routes mounts at /outreach/calendly/webhook, so an
# already-registered Calendly subscription pointed at the pre-existing
# /calendly/webhook path keeps working without re-registration. No logic
# duplicated: this is the same function object, just also reachable at the
# un-prefixed path.
app.add_api_route("/calendly/webhook", calendly_webhook, methods=["POST"])


class _LoginBody(BaseModel):
    password: str = ""


@app.post("/auth/login")
def dashboard_login(body: _LoginBody):
    password = _dashboard_password()
    if not password:
        return JSONResponse({"detail": "DASHBOARD_PASSWORD is not configured on the server"}, status_code=503)
    if not hmac.compare_digest(body.password.encode(), password.encode()):
        return JSONResponse({"detail": "Incorrect password"}, status_code=401)
    return {"token": _auth_token(password)}


@app.get("/healthz")
@app.get("/livez")
def healthz() -> JSONResponse:
    """Unauthenticated process/readiness probe without exposing secrets.

    Exposed as /livez as well because Cloud Run reserves /healthz at its edge.
    """
    required = (
        "RESEARCH_SUPABASE_URL", "RESEARCH_SUPABASE_SERVICE_KEY",
        "OUTREACH_SUPABASE_URL", "OUTREACH_SUPABASE_SERVICE_KEY",
        "DASHBOARD_PASSWORD",
    )
    missing = [name for name in required if not os.environ.get(name)]
    status = 200 if not missing else 503
    return JSONResponse(
        {"status": "ok" if not missing else "misconfigured", "missing": missing},
        status_code=status,
    )
