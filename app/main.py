"""The web app.

    uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8080 --no-access-log

The access log stays off because page addresses contain the app's own tokens.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.settings import Settings
from binder.documents import read_folder
from core.clock import Clock, SystemClock
from core.engine import Engine, TokenInfo
from core.machine import ContactConfirm, ContactDeny, OwnerCheckIn, Phase
from core.outbox import Dispatcher, Sink
from core.store import Store
from demo.sessions import MAX_SKIP, NAMES, DemoSessions

HERE = Path(__file__).parent
DEMO_BINDER = HERE.parent / "demo" / "binder"
DEMO_COOKIE = "icm_demo"

PHASE_TEXT = {
    Phase.ACTIVE: "Checking in once a week",
    Phase.ALERTING: "Trying to reach the owner",
    Phase.AWAITING_CONFIRMATION: "Waiting for the trusted contact",
    Phase.PAUSED: "Paused: the contact says all is well",
    Phase.RELEASED: "The binder is open to the family",
}


def create_app(
    settings: Settings | None = None,
    *,
    clock: Clock | None = None,
    sinks: Mapping[str, Sink] | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    clock = clock or SystemClock()
    store = Store(settings.database)
    engine = Engine(store, clock)
    dispatcher = Dispatcher(engine, sinks or {})
    try:
        demo = DemoSessions(settings.demo_database)
    except Exception:
        store.close()
        raise
    demo_documents = {d.name: d for d in read_folder(DEMO_BINDER)}

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            try:
                demo.store.close()
            finally:
                store.close()

    app = FastAPI(title="In Case of Me", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    pages = Jinja2Templates(directory=HERE / "templates")
    pages.env.filters["moment"] = lambda t: f"{t:%a, %b} {t.day}, {t.year}, {t:%H:%M}"
    pages.env.globals.update(phase_text=PHASE_TEXT, names=NAMES)

    @app.middleware("http")
    async def headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
        )
        if not request.url.path.startswith("/static"):
            response.headers["Cache-Control"] = "no-store"
        if request.url.path[:3] in ("/o/", "/c/", "/f/"):
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response

    @app.get("/healthz")
    def healthz() -> JSONResponse:
        with store.reading() as db:
            db.execute("SELECT 1 FROM households LIMIT 1")
        return JSONResponse({"ok": True})

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request):
        return pages.TemplateResponse(request, "home.html")

    # --- The real household. Opening a page changes nothing; only the buttons do. ---

    def holder(token: str, role: str) -> TokenInfo:
        info = engine.find_token(token)
        if info is None or info.role != role:
            raise HTTPException(404)
        return info

    def household_page(request: Request, template: str, info: TokenInfo, **extra):
        _, state = engine.load(info.household_id)
        context = {"token": info.token, "state": state, "profile": engine.profile(info.household_id)}
        return pages.TemplateResponse(request, template, context | extra)

    def handle(info: TokenInfo, event) -> None:
        engine.handle(info.household_id, event)
        dispatcher.run_once(info.household_id)

    @app.get("/o/{token}", response_class=HTMLResponse)
    def owner_page(request: Request, token: str, done: bool = False):
        info = holder(token, "owner")
        return household_page(request, "owner.html", info, done=done,
                              awaiting_owner=engine.awaiting_owner(info.household_id))

    @app.post("/o/{token}")
    def owner_checks_in(token: str):
        handle(holder(token, "owner"), OwnerCheckIn())
        return RedirectResponse(f"/o/{token}?done=1", 303)

    @app.get("/c/{token}", response_class=HTMLResponse)
    def contact_page(request: Request, token: str):
        return household_page(request, "contact.html", holder(token, "contact"))

    @app.post("/c/{token}")
    def contact_answers(token: str, answer: Annotated[str, Form()], episode: Annotated[str, Form()]):
        info = holder(token, "contact")
        event = {"cannot_answer": ContactConfirm(episode), "is_fine": ContactDeny(episode)}.get(answer)
        if event is None:
            raise HTTPException(422)
        handle(info, event)
        return RedirectResponse(f"/c/{token}", 303)

    @app.get("/f/{token}", response_class=HTMLResponse)
    def family_page(request: Request, token: str):
        return household_page(request, "family.html", holder(token, "family"))

    # --- The try-it page ---

    def session_of(request: Request) -> str:
        session_id = request.cookies.get(DEMO_COOKIE)
        if not demo.exists(session_id):
            raise HTTPException(409, "This demo session has ended. Open /demo to start a new one.")
        return session_id

    def back_to_demo() -> RedirectResponse:
        return RedirectResponse("/demo", 303)

    @app.get("/demo", response_class=HTMLResponse)
    def demo_page(request: Request):
        session_id = request.cookies.get(DEMO_COOKIE)
        is_new = not demo.exists(session_id)
        if is_new:
            session_id = demo.create()
        response = pages.TemplateResponse(request, "demo.html", {"view": demo.view(session_id)})
        if is_new:
            response.set_cookie(
                DEMO_COOKIE, session_id, max_age=48 * 3600, httponly=True, samesite="lax", path="/demo",
                secure=settings.base_url.startswith("https://"),
            )
        return response

    @app.post("/demo/skip")
    def demo_skip(request: Request, days: Annotated[int, Form(ge=1, le=MAX_SKIP.days)]):
        demo.skip(session_of(request), timedelta(days=days))
        return back_to_demo()

    @app.post("/demo/act")
    def demo_act(request: Request, action: Annotated[str, Form()], episode: Annotated[str, Form()] = ""):
        events = {"check_in": OwnerCheckIn(), "confirm": ContactConfirm(episode), "deny": ContactDeny(episode)}
        if action not in events:
            raise HTTPException(422)
        demo.send(session_of(request), events[action])
        return back_to_demo()

    @app.post("/demo/restart")
    def demo_restart():
        response = back_to_demo()
        response.delete_cookie(DEMO_COOKIE, path="/demo")
        return response

    @app.get("/demo/binder", response_class=HTMLResponse)
    def demo_binder(request: Request, document: str | None = None):
        if demo.view(session_of(request)).state.phase is not Phase.RELEASED:
            raise HTTPException(403, "The binder is closed.")
        if document is not None and document not in demo_documents:
            raise HTTPException(404)
        context = {"documents": demo_documents.values(), "opened": demo_documents.get(document)}
        return pages.TemplateResponse(request, "demo_binder.html", context)

    return app
