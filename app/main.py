import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Literal

from authlib.integrations.starlette_client import OAuth, OAuthError
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, field_validator
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware

from app import config, emailer, events, gcal, sheets

logger = logging.getLogger("uvicorn.error")

WORKER_INTERVAL_SECONDS = 3600


async def _notify_promotions(promoted: list[dict]) -> None:
    for p in promoted:
        subject, text, html_body = emailer.build_promotion_email(p["name"], p)
        await run_in_threadpool(emailer.send_or_queue, p["email"], subject, text, html_body)


async def _auto_promote_and_notify(event_id: int) -> None:
    """Fire-and-forget: never lets promotion/email problems break a request."""
    try:
        promoted = await run_in_threadpool(events.auto_promote, event_id)
        await _notify_promotions(promoted)
    except Exception:
        logger.exception("Waitlist auto-promotion failed for event %s", event_id)


async def _background_worker() -> None:
    """Hourly: bump waitlists for events inside the 4-day window, then retry
    any queued emails that are due."""
    while True:
        try:
            for event in await run_in_threadpool(events.events_in_promotion_window):
                await _auto_promote_and_notify(event["id"])
            for event in await run_in_threadpool(events.events_needing_reminder):
                signups = await run_in_threadpool(events.confirmed_signups, event["id"])
                for person in signups:
                    subject, text, html_body = emailer.build_reminder_email(
                        person["name"],
                        {
                            "event_name": event["name"],
                            "date": event["date"],
                            "start_time": event["start_time"],
                            "end_time": event["end_time"],
                            "location": event["location"],
                        },
                    )
                    await run_in_threadpool(
                        emailer.send_or_queue, person["email"], subject, text, html_body
                    )
                await run_in_threadpool(events.mark_reminder_sent, event["id"])
                logger.info(
                    "48h reminders handled for event %s (%s recipients)",
                    event["id"], len(signups),
                )
            await run_in_threadpool(emailer.process_email_queue)
        except Exception:
            logger.exception("Background worker pass failed")
        await asyncio.sleep(WORKER_INTERVAL_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    worker = asyncio.create_task(_background_worker())
    yield
    worker.cancel()


app = FastAPI(title="BHT Volunteer Hours Portal", lifespan=lifespan)

events.init_db()

app.add_middleware(
    SessionMiddleware,
    secret_key=config.SESSION_SECRET,
    max_age=config.SESSION_MAX_AGE_SECONDS,
    https_only=config.COOKIE_SECURE,
    same_site="lax",
)

app.mount("/static", StaticFiles(directory=config.PROJECT_ROOT / "static"), name="static")
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")

# Cache-buster: StaticFiles sends no Cache-Control, so browsers heuristically
# cache styles.css and miss updates. Versioning the URL by mtime forces a
# fresh fetch whenever the file changes.
templates.env.globals["static_version"] = int(
    (config.PROJECT_ROOT / "static" / "styles.css").stat().st_mtime
)

@app.exception_handler(RequestValidationError)
async def _validation_error(request: Request, exc: RequestValidationError):
    """The pages read {"error": ...} off failed responses; FastAPI's default
    {"detail": [...]} body left them showing a bare "undefined"."""
    first = exc.errors()[0] if exc.errors() else {}
    message = str(first.get("msg", "")).removeprefix("Value error, ")
    return JSONResponse(
        {"error": message or "Please check the form and try again."}, status_code=422
    )


oauth = OAuth()
oauth.register(
    name="google",
    client_id=config.GOOGLE_CLIENT_ID,
    client_secret=config.GOOGLE_CLIENT_SECRET,
    server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
    client_kwargs={"scope": "openid email profile"},
)


def _session_email(request: Request) -> str | None:
    return request.session.get("email")


def _is_admin(email: str | None) -> bool:
    return bool(email) and email.lower() == config.ADMIN_EMAIL


async def _is_lead(email: str | None) -> bool:
    if not email:
        return False
    if _is_admin(email):
        return True
    lead_set = await run_in_threadpool(events.get_lead_set)
    return email.lower() in lead_set


async def _account_type(email: str) -> str | None:
    return await run_in_threadpool(events.get_account_type, email)


def _pretty_date(iso_date: str) -> str:
    try:
        return datetime.strptime(iso_date, "%Y-%m-%d").strftime("%B %-d, %Y")
    except ValueError:
        return iso_date


def _pretty_time_range(start_time: str, end_time: str) -> str:
    def fmt(t: str) -> str:
        try:
            return datetime.strptime(t, "%H:%M").strftime("%-I:%M %p")
        except ValueError:
            return t

    if not start_time:
        return ""
    if end_time:
        return f"{fmt(start_time)} – {fmt(end_time)}"
    return fmt(start_time)


@app.get("/")
async def index(request: Request):
    if _session_email(request):
        return RedirectResponse("/dashboard")
    return RedirectResponse("/login")


@app.get("/login")
async def login(request: Request):
    if _session_email(request):
        return RedirectResponse("/dashboard")
    error = request.session.pop("login_error", None)
    return templates.TemplateResponse(request, "login.html", {"error": error})


@app.get("/auth/google")
async def auth_google(request: Request):
    return await oauth.google.authorize_redirect(request, config.OAUTH_REDIRECT_URI)


@app.get("/auth/callback")
async def auth_callback(request: Request):
    try:
        token = await oauth.google.authorize_access_token(request)
    except OAuthError:
        request.session["login_error"] = "Sign-in was cancelled or failed. Please try again."
        return RedirectResponse("/login")

    userinfo = token.get("userinfo") or {}
    email = userinfo.get("email")
    if not email:
        request.session["login_error"] = "Google did not return an email address. Please try again."
        return RedirectResponse("/login")

    request.session["email"] = email
    request.session["name"] = userinfo.get("name", "")
    return RedirectResponse("/dashboard")


@app.get("/dashboard")
async def dashboard(request: Request):
    email = _session_email(request)
    if not email:
        return RedirectResponse("/login")
    account_type = await _account_type(email)
    if account_type is None:
        return RedirectResponse("/choose-account")
    if not await run_in_threadpool(events.waiver_valid, email):
        return RedirectResponse("/waiver")
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "email": email,
            "display_name": request.session.get("name", ""),
            "account_type": account_type,
            "is_lead": await _is_lead(email),
            "active_page": "dashboard",
        },
    )


@app.get("/choose-account")
async def choose_account(request: Request):
    email = _session_email(request)
    if not email:
        return RedirectResponse("/login")
    current = await _account_type(email)
    return templates.TemplateResponse(
        request, "choose_account.html", {"email": email, "current": current}
    )


class AccountTypeBody(BaseModel):
    account_type: Literal["volunteer", "parent"]


@app.post("/account-type")
async def set_account_type(request: Request, body: AccountTypeBody):
    email = _session_email(request)
    if not email:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    await run_in_threadpool(events.set_account_type, email, body.account_type)
    return {"ok": True, "account_type": body.account_type}


@app.get("/waiver")
async def waiver_page(request: Request):
    email = _session_email(request)
    if not email:
        return RedirectResponse("/login")
    if await _account_type(email) is None:
        return RedirectResponse("/choose-account")
    if await run_in_threadpool(events.waiver_valid, email):
        return RedirectResponse("/dashboard")
    today = datetime.now()
    return templates.TemplateResponse(
        request,
        "waiver.html",
        {
            "email": email,
            "today": today.strftime("%Y-%m-%d"),
            # Prefill for the blanks in the "executed on this ___ day of ___,
            # 202__" opening line; the page keeps them in sync as the user types.
            "today_day": today.strftime("%d").lstrip("0"),
            "today_month": today.strftime("%B"),
            "today_year_suffix": today.strftime("%y")[-1:],
        },
    )


class WaiverBody(BaseModel):
    volunteer_signature: str = Field(max_length=200)
    guardian_signature: str = Field(max_length=200)
    signed_date: str
    phone: str = Field(max_length=40)
    media_consent: Literal["grant", "deny"]
    esign_ack: bool

    @field_validator("volunteer_signature", "guardian_signature")
    @classmethod
    def _valid_signature(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 2:
            raise ValueError("Please type the full legal name for both signatures.")
        return v

    @field_validator("signed_date")
    @classmethod
    def _valid_date(cls, v: str) -> str:
        try:
            datetime.strptime(v, "%Y-%m-%d")
        except ValueError:
            raise ValueError("Please pick a valid date.")
        return v

    @field_validator("phone")
    @classmethod
    def _valid_phone(cls, v: str) -> str:
        digits = "".join(c for c in v if c.isdigit())
        if not 10 <= len(digits) <= 15:
            raise ValueError("Please enter a phone number with at least 10 digits.")
        return v.strip()

    @field_validator("esign_ack")
    @classmethod
    def _must_ack(cls, v: bool) -> bool:
        if not v:
            raise ValueError(
                "Please acknowledge that your electronic signature is legally binding."
            )
        return v


@app.post("/waiver")
async def sign_waiver(request: Request, body: WaiverBody):
    email = _session_email(request)
    if not email:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    await run_in_threadpool(
        events.save_waiver,
        email,
        body.volunteer_signature,
        body.guardian_signature,
        body.signed_date,
        body.phone,
        body.media_consent,
        body.esign_ack,
    )
    return {"ok": True}


class ChildBody(BaseModel):
    email: str = Field(min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@app.get("/children-data")
async def children_data(request: Request):
    email = _session_email(request)
    if not email:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    if await _account_type(email) != "parent":
        return JSONResponse({"error": "Only parent accounts have linked children."}, status_code=403)
    children = await run_in_threadpool(events.list_children, email)
    result = []
    for child_email in children:
        try:
            summary = await run_in_threadpool(sheets.volunteer_summary, child_email)
        except Exception:
            summary = {"email": child_email, "name": "", "total_hours": 0,
                       "events": [], "record_count": 0, "error": True}
        upcoming = await run_in_threadpool(events.upcoming_signups_for_email, child_email)
        for u in upcoming:
            u["pretty_date"] = _pretty_date(u["date"])
            u["pretty_time"] = _pretty_time_range(u["start_time"], u["end_time"])
        summary["upcoming"] = upcoming
        result.append(summary)
    return {"children": result}


@app.post("/children")
async def add_child(request: Request, body: ChildBody):
    email = _session_email(request)
    if not email:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    if await _account_type(email) != "parent":
        return JSONResponse({"error": "Only parent accounts can link children."}, status_code=403)
    child_email = body.email.strip()
    try:
        summary = await run_in_threadpool(sheets.volunteer_summary, child_email)
    except Exception:
        return JSONResponse(
            {"error": "Could not check volunteer records right now. Please try again later."},
            status_code=502,
        )
    if summary["record_count"] == 0:
        return JSONResponse(
            {"error": "No volunteer records found for that email — "
                      "double-check the address they check in with."},
            status_code=400,
        )
    added = await run_in_threadpool(events.add_child, email, child_email)
    if not added:
        return JSONResponse({"error": "That child is already linked."}, status_code=400)
    return {"ok": True}


@app.post("/children/remove")
async def remove_child(request: Request, body: ChildBody):
    email = _session_email(request)
    if not email:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    removed = await run_in_threadpool(events.remove_child, email, body.email.strip())
    if not removed:
        return JSONResponse({"error": "That email isn't linked."}, status_code=404)
    return {"ok": True}


@app.get("/dashboard-data")
async def dashboard_data(request: Request):
    email = _session_email(request)
    if not email:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    try:
        summary = await run_in_threadpool(sheets.volunteer_summary, email)
    except Exception:
        return JSONResponse(
            {"error": "Could not load volunteer records right now. Please try again later."},
            status_code=502,
        )
    return summary


class EventBody(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    date: str
    description: str = Field(default="", max_length=2000)
    location: str = Field(default="", max_length=300)
    total_slots: int = Field(ge=1, le=10000)
    lead_slots: int = Field(ge=0, le=1000)
    waitlist_slots: int = Field(ge=0, le=1000)
    start_time: str = Field(default="", max_length=5)
    end_time: str = Field(default="", max_length=5)
    # Set by the releases page: create this as an unpublished draft. Ignored on
    # edit, which never changes publication state.
    draft: bool = False

    @field_validator("date")
    @classmethod
    def _valid_iso_date(cls, v: str) -> str:
        try:
            datetime.strptime(v, "%Y-%m-%d")
        except ValueError:
            raise ValueError("date must be YYYY-MM-DD")
        return v

    @field_validator("start_time", "end_time")
    @classmethod
    def _valid_time(cls, v: str) -> str:
        if v:
            try:
                datetime.strptime(v, "%H:%M")
            except ValueError:
                raise ValueError("time must be HH:MM")
        return v


class RemoveSignupBody(BaseModel):
    signup_id: int


def _decorate_events(event_list: list[dict], is_lead: bool) -> None:
    """Add per-pool spot counts and display fields each event card needs."""
    for ev in event_list:
        ev["volunteer_spots_left"] = max(ev["total_slots"] - len(ev["volunteers"]), 0)
        ev["lead_spots_left"] = max(ev["lead_slots"] - len(ev["leads"]), 0)
        ev["waitlist_spots_left"] = max(ev["waitlist_slots"] - len(ev["waitlist"]), 0)
        ev["my_spots_left"] = ev["lead_spots_left"] if is_lead else ev["volunteer_spots_left"]
        ev["can_cancel"] = ev["user_signed_up"] and (
            is_lead or events.can_cancel(ev["date"], ev["start_time"])
        )
        ev["pretty_date"] = _pretty_date(ev["date"])
        ev["pretty_time"] = _pretty_time_range(ev["start_time"], ev["end_time"])
        ev["gcal_url"] = gcal.gcal_url(
            ev["name"], ev["date"], ev["start_time"], ev["end_time"],
            ev["location"], ev["description"],
        )


def _group_by_month(event_list: list[dict]) -> list[dict]:
    """Split date-sorted events into [{key, label, events}] month buckets.

    list_upcoming/list_past already sort by date, so a single pass keeps their
    ascending/descending order for free.
    """
    groups: list[dict] = []
    for ev in event_list:
        key = ev["date"][:7]
        if not groups or groups[-1]["key"] != key:
            groups.append({"key": key, "label": events.month_label(ev["date"]), "events": []})
        groups[-1]["events"].append(ev)
    return groups


@app.get("/events")
async def events_page(request: Request):
    email = _session_email(request)
    if not email:
        return RedirectResponse("/login")
    account_type = await _account_type(email)
    if account_type is None:
        return RedirectResponse("/choose-account")
    if not await run_in_threadpool(events.waiver_valid, email):
        return RedirectResponse("/waiver")
    is_lead = await _is_lead(email)
    is_admin = _is_admin(email)
    lead_emails = await run_in_threadpool(events.list_leads) if is_admin else []
    event_list = await run_in_threadpool(events.list_upcoming, email)
    _decorate_events(event_list, is_lead)
    return templates.TemplateResponse(
        request,
        "events.html",
        {
            "events": event_list,
            "event_months": _group_by_month(event_list),
            "is_lead": is_lead,
            "is_admin": is_admin,
            "is_volunteer": account_type == "volunteer",
            "lead_emails": lead_emails,
            "admin_email": config.ADMIN_EMAIL,
            "active_page": "events",
            "past": False,
        },
    )


@app.get("/past-events")
async def past_events_page(request: Request):
    email = _session_email(request)
    if not email:
        return RedirectResponse("/login")
    account_type = await _account_type(email)
    if account_type is None:
        return RedirectResponse("/choose-account")
    is_lead = await _is_lead(email)
    is_admin = _is_admin(email)
    event_list = await run_in_threadpool(events.list_past, email)
    _decorate_events(event_list, is_lead)
    return templates.TemplateResponse(
        request,
        "events.html",
        {
            "events": event_list,
            "event_months": _group_by_month(event_list),
            "is_lead": is_lead,
            "is_admin": is_admin,
            "is_volunteer": account_type == "volunteer",
            "lead_emails": [],
            "admin_email": config.ADMIN_EMAIL,
            "active_page": "events",
            "past": True,
        },
    )


@app.get("/releases")
async def releases_page(request: Request):
    email = _session_email(request)
    if not email:
        return RedirectResponse("/login")
    account_type = await _account_type(email)
    if account_type is None:
        return RedirectResponse("/choose-account")
    if not await run_in_threadpool(events.waiver_valid, email):
        return RedirectResponse("/waiver")
    if not await _is_lead(email):
        return RedirectResponse("/events")
    drafts = await run_in_threadpool(events.list_drafts, email)
    _decorate_events(drafts, True)
    published = await run_in_threadpool(events.published_month_counts)
    return templates.TemplateResponse(
        request,
        "releases.html",
        {
            "draft_months": _group_by_month(drafts),
            "draft_count": len(drafts),
            "published_months": published,
            "is_lead": True,
            "is_admin": _is_admin(email),
            "active_page": "releases",
        },
    )


@app.post("/releases/{month}/publish")
async def publish_release(request: Request, month: str):
    email = _session_email(request)
    if not email:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    if not await _is_lead(email):
        return JSONResponse({"error": "Only leads can publish events."}, status_code=403)
    try:
        datetime.strptime(month, "%Y-%m")
    except ValueError:
        return JSONResponse({"error": "Month must be YYYY-MM."}, status_code=400)
    count = await run_in_threadpool(events.publish_month, month)
    if count == 0:
        return JSONResponse(
            {"error": "There are no unpublished events left in that month."},
            status_code=400,
        )
    return {"ok": True, "published": count}


@app.post("/events")
async def create_event(request: Request, body: EventBody):
    email = _session_email(request)
    if not email:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    if not await _is_lead(email):
        return JSONResponse({"error": "Only leads can create events."}, status_code=403)
    event_id = await run_in_threadpool(
        events.create_event,
        body.name.strip(),
        body.date,
        body.start_time,
        body.end_time,
        body.description.strip(),
        body.location.strip(),
        body.total_slots,
        body.lead_slots,
        body.waitlist_slots,
        email.lower(),
        not body.draft,
    )
    return {"ok": True, "event_id": event_id}


@app.post("/events/{event_id}/edit")
async def edit_event(request: Request, event_id: int, body: EventBody):
    email = _session_email(request)
    if not email:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    if not await _is_lead(email):
        return JSONResponse({"error": "Only leads can edit events."}, status_code=403)
    before = await run_in_threadpool(events.get_event, event_id)
    try:
        found = await run_in_threadpool(
            events.update_event,
            event_id,
            body.name.strip(),
            body.date,
            body.start_time,
            body.end_time,
            body.description.strip(),
            body.location.strip(),
            body.total_slots,
            body.lead_slots,
            body.waitlist_slots,
        )
    except events.SlotsBelowSignupsError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    if not found:
        return JSONResponse({"error": "Event not found."}, status_code=404)
    slots_grew = before is not None and (
        body.total_slots > before["total_slots"] or body.lead_slots > before["lead_slots"]
    )
    if slots_grew and events.in_promotion_window(body.date, body.start_time):
        await _auto_promote_and_notify(event_id)
    return {"ok": True}


@app.post("/events/{event_id}/delete")
async def delete_event(request: Request, event_id: int):
    email = _session_email(request)
    if not email:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    if not await _is_lead(email):
        return JSONResponse({"error": "Only leads can delete events."}, status_code=403)
    deleted = await run_in_threadpool(events.delete_event, event_id)
    if not deleted:
        return JSONResponse({"error": "Event not found."}, status_code=404)
    return {"ok": True}


class CancelEventBody(BaseModel):
    reason: str = Field(min_length=1, max_length=1000)


@app.post("/events/{event_id}/cancel")
async def cancel_event(request: Request, event_id: int, body: CancelEventBody):
    email = _session_email(request)
    if not email:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    if not await _is_lead(email):
        return JSONResponse({"error": "Only leads can cancel events."}, status_code=403)
    event = await run_in_threadpool(events.get_event, event_id)
    if event is None:
        return JSONResponse({"error": "Event not found."}, status_code=404)
    if event["cancelled_at"]:
        return JSONResponse(
            {"error": "This event is already cancelled."}, status_code=400
        )
    if event["date"] < datetime.now().strftime("%Y-%m-%d"):
        return JSONResponse(
            {"error": "Past events can't be cancelled."}, status_code=400
        )
    reason = body.reason.strip()
    await run_in_threadpool(events.cancel_event, event_id, reason)
    signups = await run_in_threadpool(events.event_signups, event_id)
    for person in signups:
        subject, text, html_body = emailer.build_cancellation_email(
            person["name"],
            {
                "event_name": event["name"],
                "date": event["date"],
                "start_time": event["start_time"],
                "end_time": event["end_time"],
                "location": event["location"],
            },
            reason,
        )
        await run_in_threadpool(
            emailer.send_or_queue, person["email"], subject, text, html_body
        )
    return {"ok": True, "notified": len(signups)}


class SignupBody(BaseModel):
    waitlist: bool = False


@app.post("/events/{event_id}/signup")
async def signup_for_event(request: Request, event_id: int, body: SignupBody | None = None):
    email = _session_email(request)
    if not email:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    if await _account_type(email) != "volunteer":
        return JSONResponse(
            {"error": "Parent accounts can view events but can't sign up — "
                      "switch to a volunteer account if this is wrong."},
            status_code=403,
        )
    if not await run_in_threadpool(events.waiver_valid, email):
        return JSONResponse(
            {"error": "Please sign the volunteer waiver before signing up."},
            status_code=403,
        )
    name = request.session.get("name") or email
    role = "lead" if await _is_lead(email) else "volunteer"
    status = "waitlist" if body and body.waitlist else "confirmed"
    if status == "waitlist" and role == "lead":
        return JSONResponse(
            {"error": "Leads can't join the waitlist — sign up for a lead spot instead."},
            status_code=400,
        )
    try:
        await run_in_threadpool(events.add_signup, event_id, email, name, role, status)
    except events.EventsError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    if status == "waitlist":
        event = await run_in_threadpool(events.get_event, event_id)
        if event and events.in_promotion_window(event["date"], event["start_time"]):
            await _auto_promote_and_notify(event_id)
    return {"ok": True}


@app.post("/events/{event_id}/cancel-signup")
async def cancel_signup(request: Request, event_id: int):
    email = _session_email(request)
    if not email:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    if await _account_type(email) != "volunteer":
        return JSONResponse(
            {"error": "Parent accounts can view events but can't sign up — "
                      "switch to a volunteer account if this is wrong."},
            status_code=403,
        )
    event = await run_in_threadpool(events.get_event, event_id)
    if event is None:
        return JSONResponse({"error": "Event not found."}, status_code=404)
    own = await run_in_threadpool(events.get_own_signup, event_id, email)
    if own is None:
        return JSONResponse({"error": "You're not signed up for this event."}, status_code=400)
    # Leaving the waitlist burns no spot, so the 48-hour rule only guards
    # confirmed signups — and leads are exempt entirely.
    if (
        own["status"] == "confirmed"
        and not await _is_lead(email)
        and not events.can_cancel(event["date"], event["start_time"])
    ):
        return JSONResponse(
            {
                "error": "Cancellations within 48 hours of the event must go "
                "through a lead — please email us."
            },
            status_code=403,
        )
    await run_in_threadpool(events.cancel_own_signup, event_id, email)
    if own["status"] == "confirmed" and events.in_promotion_window(
        event["date"], event["start_time"]
    ):
        await _auto_promote_and_notify(event_id)
    return {"ok": True}


@app.post("/events/{event_id}/promote-signup")
async def promote_signup(request: Request, event_id: int, body: RemoveSignupBody):
    email = _session_email(request)
    if not email:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    if not await _is_lead(email):
        return JSONResponse({"error": "Only leads can promote signups."}, status_code=403)
    try:
        person = await run_in_threadpool(events.promote_signup, event_id, body.signup_id)
    except events.EventsError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    event = await run_in_threadpool(events.get_event, event_id)
    if event:
        subject, text, html_body = emailer.build_promotion_email(
            person["name"],
            {
                "event_name": event["name"],
                "date": event["date"],
                "start_time": event["start_time"],
                "end_time": event["end_time"],
                "location": event["location"],
            },
        )
        await run_in_threadpool(
            emailer.send_or_queue, person["email"], subject, text, html_body
        )
    return {"ok": True}


@app.post("/events/{event_id}/remove-signup")
async def remove_signup(request: Request, event_id: int, body: RemoveSignupBody):
    email = _session_email(request)
    if not email:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    if not await _is_lead(email):
        return JSONResponse({"error": "Only leads can remove signups."}, status_code=403)
    removed = await run_in_threadpool(events.remove_signup, event_id, body.signup_id)
    if removed is None:
        return JSONResponse({"error": "Signup not found for this event."}, status_code=404)
    if removed["status"] == "confirmed":
        event = await run_in_threadpool(events.get_event, event_id)
        if event and events.in_promotion_window(event["date"], event["start_time"]):
            await _auto_promote_and_notify(event_id)
    return {"ok": True}


class LeadBody(BaseModel):
    email: str = Field(min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@app.post("/leads")
async def add_lead(request: Request, body: LeadBody):
    email = _session_email(request)
    if not email:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    if not _is_admin(email):
        return JSONResponse(
            {"error": "Only the admin can edit the leads list."}, status_code=403
        )
    added = await run_in_threadpool(events.add_lead, body.email.strip(), email.lower())
    if not added:
        return JSONResponse({"error": "That email is already a lead."}, status_code=400)
    return {"ok": True}


@app.post("/leads/remove")
async def remove_lead(request: Request, body: LeadBody):
    email = _session_email(request)
    if not email:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    if not _is_admin(email):
        return JSONResponse(
            {"error": "Only the admin can edit the leads list."}, status_code=403
        )
    if body.email.strip().lower() == config.ADMIN_EMAIL:
        return JSONResponse(
            {"error": "The admin can't be removed from the leads list."}, status_code=400
        )
    removed = await run_in_threadpool(events.remove_lead, body.email.strip())
    if not removed:
        return JSONResponse({"error": "That email isn't a lead."}, status_code=404)
    return {"ok": True}


class VerificationRequest(BaseModel):
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)


@app.post("/request-verification-email")
async def request_verification_email(request: Request, body: VerificationRequest):
    email = _session_email(request)
    if not email:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)

    try:
        summary = await run_in_threadpool(sheets.volunteer_summary, email)
    except Exception:
        return JSONResponse(
            {"error": "Could not load volunteer records right now. Please try again later."},
            status_code=502,
        )
    if summary["record_count"] == 0:
        return JSONResponse(
            {"error": "No volunteer records found for this account."}, status_code=400
        )

    try:
        await run_in_threadpool(
            emailer.send_verification_email,
            email,
            body.first_name.strip(),
            body.last_name.strip(),
            summary,
        )
    except emailer.EmailConfigError:
        return JSONResponse(
            {"error": "Email sending isn't configured yet — contact the temple admin."},
            status_code=503,
        )
    except Exception:
        return JSONResponse(
            {"error": "Couldn't send the email right now. Please try again later."},
            status_code=502,
        )

    return {"ok": True, "sent_to": email}


@app.post("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)
