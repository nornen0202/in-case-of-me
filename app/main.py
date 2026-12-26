"""The web app.

    uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8080 --no-access-log

The access log stays off because page addresses contain the app's own tokens.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from secrets import token_urlsafe
from threading import Thread
from typing import Annotated

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.settings import Settings
from app.inbox import letters
from app.record import RecordFile
from binder.desk import Desk
from binder.recheck import in_words, line_for
from binder.documents import split
from binder.sources import LocalFolder
from core.clock import Clock, SystemClock
from core.engine import ANCHOR_NOT_REACHED, Engine, TokenInfo
from core.machine import ContactConfirm, ContactDeny, Ignored, OwnerCheckIn, Phase
from core.outbox import Dispatcher, Inbox, Sink
from core.store import Store
from demo.sessions import KEEP_FOR, MAX_SKIP, DemoSessions
from gateway.anchors import PineconeAnchors

HERE = Path(__file__).parent
DEMO_BINDER = HERE.parent / "demo" / "binder"
DEMO_ANSWERS = HERE.parent / "demo" / "answers.json"
COMMIT = HERE.parent / "COMMIT"  # written by ops/deploy.py
DEMO_COOKIE = "icm_demo"

# Every form carries a fresh id. Sending the same form twice changes things only once.
RequestId = Annotated[str, Form(min_length=8, max_length=64)]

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
    anchors: PineconeAnchors | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    clock = clock or SystemClock()
    store = Store(settings.database)
    # Only for the real household's links. The try-it page has engines of its own, without it.
    anchors = anchors or PineconeAnchors.from_env()
    engine = Engine(store, clock, anchors)
    record = RecordFile(settings.data_dir)
    dispatcher = Dispatcher(engine, {"inbox": Inbox(engine)} if sinks is None else sinks)
    try:
        demo = DemoSessions(settings.demo_database)
    except Exception:
        store.close()
        raise
    demo_documents = {d.name: d for d in LocalFolder(DEMO_BINDER).documents()}
    passages = [chunk for document in demo_documents.values() for chunk in split(document)]
    desk = Desk(DEMO_ANSWERS, passages)
    commit = COMMIT.read_text(encoding="ascii").strip()[:7] if COMMIT.exists() else None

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
    pages.env.globals.update(phase_text=PHASE_TEXT, new_request_id=lambda: token_urlsafe(12))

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
        if request.url.path[:3] in ("/o/", "/c/", "/i/", "/f/"):
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response

    @app.get("/healthz")
    def healthz() -> JSONResponse:
        with store.reading() as db:
            db.execute("SELECT 1 FROM households LIMIT 1")
        return JSONResponse({"ok": True, "commit": commit})

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request):
        last = record.read()
        rechecked = in_words(last.recheck.get("answers", {}))
        return pages.TemplateResponse(request, "home.html", {"last": last, "rechecked": rechecked})

    # --- The real household. Opening a page changes nothing; only the buttons do. ---

    def holder(token: str, role: str) -> TokenInfo:
        info = engine.find_token(token)
        if info is None or info.role != role:
            raise HTTPException(404)
        return info

    def wake_anchors(info: TokenInfo) -> None:
        """In the background, so that the connection is awake when a button is pressed."""
        if anchors:
            Thread(target=anchors.wake_up, args=(info.household_id,), daemon=True).start()

    def household_page(request: Request, template: str, info: TokenInfo, **extra):
        wake_anchors(info)
        _, state = engine.load(info.household_id)
        profile = engine.profile(info.household_id)
        context = {
            "token": info.token, "state": state, "profile": profile,
            "letters": letters(store, info.household_id, info.recipient, profile),
        }
        return pages.TemplateResponse(request, template, context | extra)

    def handle(info: TokenInfo, event, request_id: str) -> list:
        # A confirmation needs the anchor before it is saved. Everything else is saved first.
        with anchors.within(6 if isinstance(event, ContactConfirm) else 2) if anchors else nullcontext():
            _, actions = engine.handle(info.household_id, event, request_id=request_id)
            dispatcher.run_once(info.household_id)
            if anchors:
                engine.catch_up(info.household_id)
        return actions

    @app.get("/o/{token}", response_class=HTMLResponse)
    def owner_page(request: Request, token: str, done: bool = False):
        return household_page(request, "owner.html", holder(token, "owner"), done=done)

    @app.post("/o/{token}")
    def owner_checks_in(token: str, request_id: RequestId):
        handle(holder(token, "owner"), OwnerCheckIn(), request_id)
        return RedirectResponse(f"/o/{token}?done=1", 303)

    @app.get("/c/{token}", response_class=HTMLResponse)
    def contact_page(request: Request, token: str, again: bool = False):
        return household_page(request, "contact.html", holder(token, "contact"), again=again)

    @app.post("/c/{token}")
    def contact_answers(
        token: str, answer: Annotated[str, Form()], episode: Annotated[str, Form()], request_id: RequestId
    ):
        info = holder(token, "contact")
        event = {"cannot_answer": ContactConfirm(episode), "is_fine": ContactDeny(episode)}.get(answer)
        if event is None:
            raise HTTPException(422)
        actions = handle(info, event, request_id)
        not_yet = any(isinstance(a, Ignored) and a.reason == ANCHOR_NOT_REACHED for a in actions)
        return RedirectResponse(f"/c/{token}" + "?again=1" * not_yet, 303)

    @app.get("/i/{token}", response_class=HTMLResponse)
    def member_page(request: Request, token: str):
        """A family member's inbox. It has the link to the binder only while the binder is open."""
        info = holder(token, "member")
        opened = engine.active_token(info.household_id, info.recipient, "family")
        return household_page(request, "member.html", info, binder_token=opened)

    @app.get("/f/{token}", response_class=HTMLResponse)
    def family_page(request: Request, token: str):
        info = holder(token, "family")
        if anchors:
            with anchors.within(4):
                shown, _ = engine.family_may_read(info.household_id)
                if not shown:
                    engine.catch_up(info.household_id)
            if not shown:
                wake_anchors(info)
                holder(token, "family")  # 404 if the check has just closed the binder
                return pages.TemplateResponse(request, "not_now.html", status_code=503, headers={"Retry-After": "60"})
        return household_page(request, "family.html", info)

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
        if not demo.exists(session_id):
            session_id = demo.create()
        response = pages.TemplateResponse(request, "demo.html", {"view": demo.view(session_id)})
        response.set_cookie(
            DEMO_COOKIE, session_id, max_age=int(KEEP_FOR.total_seconds()), httponly=True, samesite="lax",
            path="/demo", secure=settings.base_url.startswith("https://"),
        )
        return response

    @app.post("/demo/skip")
    def demo_skip(request: Request, days: Annotated[int, Form(ge=1, le=MAX_SKIP.days)], request_id: RequestId):
        demo.skip(session_of(request), timedelta(days=days), request_id)
        return back_to_demo()

    @app.post("/demo/act")
    def demo_act(
        request: Request, action: Annotated[str, Form()], request_id: RequestId,
        episode: Annotated[str, Form()] = "",
    ):
        events = {"check_in": OwnerCheckIn(), "confirm": ContactConfirm(episode), "deny": ContactDeny(episode)}
        if action not in events:
            raise HTTPException(422)
        demo.send(session_of(request), events[action], request_id)
        return back_to_demo()

    @app.post("/demo/restart")
    def demo_restart():
        response = back_to_demo()
        response.delete_cookie(DEMO_COOKIE, path="/demo")
        return response

    @app.get("/demo/binder", response_class=HTMLResponse)
    def demo_binder(request: Request, document: str | None = None, question: str | None = None):
        """`question` is the id of a preset question. There is no way to send words of your own."""
        if demo.view(session_of(request)).state.phase is not Phase.RELEASED:
            raise HTTPException(403, "The binder is closed.")
        if (document is not None and document not in demo_documents) or (
            question is not None and question not in desk.questions
        ):
            raise HTTPException(404)
        context = {
            "documents": demo_documents.values(), "opened": demo_documents.get(document),
            "questions": desk.questions, "asked": question,
            "reply": desk.ask(question) if question is not None else None,
        }
        if question is not None and (recheck := record.read().recheck):
            day = datetime.fromisoformat(recheck["date"])
            context["rechecked"] = f"{day:%B} {day.day}: {line_for(recheck.get('answers', {}).get(question))}"
        return pages.TemplateResponse(request, "demo_binder.html", context)

    return app
