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
from starlette.exceptions import HTTPException as AnyHTTPException

from app.follower import Follower
from app.gate import may_read
from app.inbox import letters
from app.limits import BodyLimit
from app.paper import draw
from app.proof import MEASURED, public_rows
from app.record import ANCHOR_TEXT, RecordFile
from app.settings import Settings
from app.shelves import shelve
from app.sleep import SleepWatch, in_words as time_in_words
from binder.desk import Desk
from binder.recheck import in_words, line_for
from binder.documents import split
from binder.sources import LocalFolder
from core import ledger
from core.clock import Clock, SystemClock
from core.engine import ANCHOR_NOT_REACHED, Engine, TokenInfo, UnknownHousehold
from core.machine import ContactConfirm, ContactDeny, Ignored, OwnerCheckIn, Phase
from core.outbox import Dispatcher, Inbox, Sink
from core.store import Store
from demo.sessions import MAX_SESSIONS, MAX_SKIP, PROFILE, Busy, DemoSessions, NoRoom, StoryEnds, TooManyPresses
from demo.story import tell
from gateway.anchors import PineconeAnchors

HERE = Path(__file__).parent
DEMO_BINDER = HERE.parent / "demo" / "binder"
DEMO_ANSWERS = HERE.parent / "demo" / "answers.json"
COMMIT = HERE.parent / "COMMIT"  # written by ops/deploy.py
DEMO_COOKIE = "icm_demo"
COOKIE_SECONDS = 24 * 60 * 60  # longer than the copy lives, so that the page can say that it is gone
MOST_ROWS = 100  # of a ledger on one page
LATEST_ROWS = 6  # the others are folded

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
    sleep: SleepWatch | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    clock = clock or SystemClock()
    store = Store(settings.database)
    # Only for the real household's links. The try-it page has engines of its own, without it.
    anchors = anchors or PineconeAnchors.from_env()
    engine = Engine(store, clock, anchors)
    follower = Follower(engine, anchors)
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
    shelves = shelve(demo_documents.values())
    sleep = sleep or SleepWatch()
    commit = COMMIT.read_text(encoding="ascii").strip()[:7] if COMMIT.exists() else None

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            try:
                follower.close()
                demo.store.close()
            finally:
                store.close()

    app = FastAPI(title="In Case of Me", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.follower, app.state.demo = follower, demo
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    pages = Jinja2Templates(directory=HERE / "templates")
    pages.env.filters["moment"] = lambda t: f"{t:%a, %b} {t.day}, {t.year}, {t:%H:%M}"
    pages.env.filters["clock"] = lambda t: f"{t:%H:%M}"
    pages.env.filters["day"] = lambda t: f"{t:%B} {t.day}"
    pages.env.filters["at"] = datetime.fromisoformat
    pages.env.filters["drawn"] = draw
    pages.env.filters["duration"] = time_in_words
    pages.env.globals.update(
        phase_text=PHASE_TEXT, new_request_id=lambda: token_urlsafe(12), latest_rows=LATEST_ROWS,
        base_url=settings.base_url, made_up=settings.made_up,
    )

    app.add_middleware(BodyLimit)

    @app.middleware("http")
    async def headers(request: Request, call_next):
        if not request.url.path.startswith("/static"):
            request.state.nap = sleep.look(record.read().run.get("clocks"))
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

    @app.exception_handler(AnyHTTPException)
    async def refused(request: Request, error: AnyHTTPException):
        return pages.TemplateResponse(
            request, "refused.html", {"status": error.status_code}, status_code=error.status_code, headers=error.headers
        )

    def in_the_way(why: str, status: int, **headers: str):
        def reply(request: Request, _error: Exception):
            context = {"status": status, "why": why, "most": MAX_SESSIONS}
            return pages.TemplateResponse(request, "refused.html", context, status_code=status, headers=headers)

        return reply

    app.add_exception_handler(NoRoom, in_the_way("full", 503, **{"Retry-After": "300"}))
    app.add_exception_handler(Busy, in_the_way("busy", 503, **{"Retry-After": "5"}))
    app.add_exception_handler(StoryEnds, in_the_way("ends", 409))
    app.add_exception_handler(TooManyPresses, in_the_way("enough", 429))
    # A copy can be deleted between `demo.exists` and its use. The real household never is.
    app.add_exception_handler(UnknownHousehold, in_the_way("gone", 409))

    @app.get("/healthz")
    def healthz() -> JSONResponse:
        with store.reading() as db:
            db.execute("SELECT 1 FROM households LIMIT 1")
        return JSONResponse({"ok": True, "commit": commit})

    # --- Public pages about the household on the real clock. They only read this disk. ---

    def public_view(request: Request) -> dict:
        now, last = clock.now(), record.read()
        household = next(iter(engine.household_ids()), None)
        return {
            "last": last, "now": now, "nap": request.state.nap, "commit": commit, "household": household,
            "state": engine.load(household)[1] if household else None,
            "next_wake": (now + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0),
        }

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request):
        view = public_view(request)
        rechecked = in_words(view["last"].recheck.get("answers", {}))
        return pages.TemplateResponse(request, "home.html", view | {"rechecked": rechecked})

    @app.get("/proof", response_class=HTMLResponse)
    def proof(request: Request):
        view, rows, check = public_view(request), [], None
        if household := view.pop("household"):
            with store.reading() as db:
                check = ledger.verify(db, household)
                rows = [(row, None) for row in public_rows(ledger.entries(db, household))]
        return pages.TemplateResponse(request, "proof.html", view | {
            "rows": rows[::-1][:MOST_ROWS], "check": check, "wake_ups": record.wake_ups(),
            "anchor_text": ANCHOR_TEXT, "days": [(date, in_words(answers)) for date, answers in record.rechecks()],
            "measured": MEASURED, "repository": settings.repository,
        })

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

    def within(seconds: float):
        """The time that the calls for one request may take together."""
        return anchors.within(seconds) if anchors else nullcontext()

    def handle(info: TokenInfo, event, request_id: str) -> list:
        # A confirmation needs the anchor before it is saved. Everything else is saved first.
        with within(6 if isinstance(event, ContactConfirm) else 2):
            _, actions = engine.handle(info.household_id, event, request_id=request_id)
            dispatcher.run_once(info.household_id)
            outside = engine.catch_up(info.household_id)
        follower.follow_up(info.household_id, outside)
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
    def family_page(request: Request, token: str, document: str | None = None, question: str | None = None):
        """The binder. Every request, also for a single document, passes the same gate."""
        info = holder(token, "family")
        with within(4):
            shown, outside = may_read(engine, info.household_id)
        if not shown:
            follower.follow_up(info.household_id, outside)
            holder(token, "family")  # if the check has closed the binder, this link has ended
            return pages.TemplateResponse(request, "not_now.html", status_code=503, headers={"Retry-After": "15"})
        return household_page(request, "family.html", info, **binder_view(document, question))

    def binder_view(document: str | None, question: str | None) -> dict:
        """`question` is the id of a preset question. There is no way to send words of your own."""
        if (document is not None and document not in demo_documents) or (
            question is not None and question not in desk.questions
        ):
            raise HTTPException(404)
        reply = desk.ask(question) if question is not None else None
        opened = demo_documents.get(document)
        quotes = [c.quote for c in reply.answer.citations if opened and c.document == opened.name] if reply else []
        view = {
            "shelves": shelves, "opened": opened, "drawn": draw(opened.text, quotes) if opened else None,
            "questions": desk.questions, "asked": question, "reply": reply,
        }
        if question is not None and (recheck := record.read().recheck):
            day = datetime.fromisoformat(recheck["date"])
            view["rechecked"] = f"{day:%B} {day.day}: {line_for(recheck.get('answers', {}).get(question))}"
        return view

    # --- The try-it page ---

    def session_of(request: Request) -> str:
        session_id = request.cookies.get(DEMO_COOKIE)
        if not demo.exists(session_id):
            raise HTTPException(409)
        return session_id

    def own_copy(request: Request) -> str:
        """A visitor gets a copy with the first press, and not for looking at the page."""
        return session_of(request) if DEMO_COOKIE in request.cookies else demo.create()

    def back_to_demo() -> RedirectResponse:
        return RedirectResponse("/demo", 303)

    def with_cookie(response, session_id: str):
        response.set_cookie(
            DEMO_COOKIE, session_id, max_age=COOKIE_SECONDS, httponly=True, samesite="lax",
            path="/demo", secure=settings.base_url.startswith("https://"),
        )
        return response

    def ignored(entry: ledger.Entry) -> str | None:
        return next((a["reason"] for a in entry.data.get("actions", ()) if a["type"] == "Ignored"), None)

    @app.get("/demo", response_class=HTMLResponse)
    def demo_page(request: Request):
        session_id = request.cookies.get(DEMO_COOKIE)
        started = demo.exists(session_id)
        view = demo.view(session_id) if started else demo.first_view()
        rows = list(zip(public_rows(view.ledger), map(ignored, view.ledger)))[::-1][:MOST_ROWS]
        response = pages.TemplateResponse(request, "demo.html", {"view": view, "rows": rows, "story": tell(view)})
        if started:
            return with_cookie(response, session_id)
        response.delete_cookie(DEMO_COOKIE, path="/demo")
        return response

    @app.post("/demo/skip")
    def demo_skip(
        request: Request, request_id: RequestId, days: Annotated[int, Form(ge=0, le=MAX_SKIP.days)] = 0,
        hours: Annotated[int, Form(ge=0, le=23)] = 0,
    ):
        delta = timedelta(days=days, hours=hours)
        if not timedelta(0) < delta <= MAX_SKIP:
            raise HTTPException(422)
        session_id = own_copy(request)
        demo.skip(session_id, delta, request_id)
        return with_cookie(back_to_demo(), session_id)

    @app.post("/demo/checkpoint")
    def demo_checkpoint(request: Request, action: Annotated[str, Form()], request_id: RequestId):
        """A saved copy of this visitor's own rows, and nothing of the Sprite."""
        actions = {"save": demo.save_checkpoint, "restore": demo.restore}
        if action not in actions:
            raise HTTPException(422)
        session_id = own_copy(request)
        actions[action](session_id, request_id)
        return with_cookie(back_to_demo(), session_id)

    @app.post("/demo/show")
    def demo_show():
        """A new story at the moment after a restore that erased an answer."""
        return with_cookie(back_to_demo(), demo.create_after_a_restore())

    @app.post("/demo/act")
    def demo_act(
        request: Request, action: Annotated[str, Form()], request_id: RequestId,
        episode: Annotated[str, Form()] = "",
    ):
        events = {"check_in": OwnerCheckIn(), "confirm": ContactConfirm(episode), "deny": ContactDeny(episode)}
        if action not in events:
            raise HTTPException(422)
        session_id = own_copy(request)
        demo.send(session_id, events[action], request_id)
        return with_cookie(back_to_demo(), session_id)

    @app.post("/demo/restart")
    def demo_restart():
        response = back_to_demo()
        response.delete_cookie(DEMO_COOKIE, path="/demo")
        return response

    @app.get("/demo/binder", response_class=HTMLResponse)
    def demo_binder(request: Request, document: str | None = None, question: str | None = None):
        if DEMO_COOKIE not in request.cookies:
            raise HTTPException(403)  # no copy yet, and in a new one the binder is closed
        session_id = session_of(request)
        if not demo.may_read(session_id):
            checkpoint = demo.view(session_id).checkpoint
            stopped = checkpoint is not None and checkpoint.prevented == "shown"
            return pages.TemplateResponse(request, "refused.html", {"status": 403, "stopped": stopped}, status_code=403)
        return pages.TemplateResponse(
            request, "demo_binder.html", {"profile": PROFILE} | binder_view(document, question)
        )

    return app
