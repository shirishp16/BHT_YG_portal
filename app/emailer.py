"""Emails sent through Mailjet: hours verification and waitlist promotions.

Sync functions — callers wrap them in run_in_threadpool, same pattern as the
Sheets calls.
"""

import html
import logging
from datetime import datetime, timedelta

from mailjet_rest import Client

from app import config, events, gcal

logger = logging.getLogger("uvicorn.error")

RETRY_DELAY = timedelta(hours=24)


class EmailConfigError(Exception):
    """Mailjet env vars are missing or the API rejected our credentials/sender."""


class EmailSendError(Exception):
    """Mailjet accepted the request but the send failed."""


def _fmt_hours(hours: float) -> str:
    return str(int(hours)) if float(hours).is_integer() else f"{hours:g}"


def _event_line(event: dict) -> str:
    dates = ", ".join(event["dates"]) if event["dates"] else "date not recorded"
    unit = "hour" if event["hours"] == 1 else "hours"
    return f"{event['event']} — {dates} — {_fmt_hours(event['hours'])} {unit}"


def _build_text_body(first_name: str, last_name: str, summary: dict) -> str:
    lines = [
        f"Namaste {first_name},",
        "",
        "This email confirms your volunteer hours completed through the Bharatiya Hindu Temple Youth Group:",
        "",
        f"Volunteer’s Full Name: {first_name} {last_name}",
        f"Total Volunteer Hours Accumulated: {_fmt_hours(summary['total_hours'])}",
        "Events Attended:",
    ]
    lines += [f"- {_event_line(event)}" for event in summary["events"]]
    lines += [
        "",
        "Please review the information above and respond to this email if any corrections are needed. "
        "This email may be used as verification of your completed BHT Youth Group volunteer hours.",
        "",
        "Please email us with any questions or concerns!",
        "",
        "Best,",
        "BHT Youth Group Leads",
    ]
    return "\n".join(lines)


def _build_html_body(first_name: str, last_name: str, summary: dict) -> str:
    first = html.escape(first_name)
    last = html.escape(last_name)
    bullets = "".join(
        f"<li>{html.escape(_event_line(event))}</li>" for event in summary["events"]
    )
    return (
        '<div style="font-family: Arial, Helvetica, sans-serif; font-size: 14px; '
        'line-height: 1.6; color: #222;">'
        f"<p>Namaste {first},</p>"
        "<p>This email confirms your volunteer hours completed through the "
        "Bharatiya Hindu Temple Youth Group:</p>"
        f"<p><strong>Volunteer’s Full Name:</strong> {first} {last}<br>"
        f"<strong>Total Volunteer Hours Accumulated:</strong> {_fmt_hours(summary['total_hours'])}<br>"
        "<strong>Events Attended:</strong></p>"
        f'<ul style="margin-top: 0;">{bullets}</ul>'
        "<p>Please review the information above and respond to this email if any corrections "
        "are needed. This email may be used as verification of your completed BHT Youth Group "
        "volunteer hours.</p>"
        "<p>Please email us with any questions or concerns!</p>"
        "<p>Best,<br>BHT Youth Group Leads</p>"
        "</div>"
    )


def send_raw(to_email: str, subject: str, text_body: str, html_body: str = "") -> None:
    """Single Mailjet send path shared by every email this app sends."""
    if not all(
        (
            config.MJ_APIKEY_PUBLIC,
            config.MJ_APIKEY_PRIVATE,
            config.MAILJET_SENDER_EMAIL,
            config.MAILJET_SENDER_NAME,
        )
    ):
        raise EmailConfigError("Mailjet environment variables are not fully configured")

    message = {
        "From": {
            "Email": config.MAILJET_SENDER_EMAIL,
            "Name": config.MAILJET_SENDER_NAME,
        },
        "To": [{"Email": to_email}],
        "Subject": subject,
        "TextPart": text_body,
    }
    if html_body:
        message["HTMLPart"] = html_body
    mailjet = Client(
        auth=(config.MJ_APIKEY_PUBLIC, config.MJ_APIKEY_PRIVATE), version="v3.1"
    )
    result = mailjet.send.create(data={"Messages": [message]})
    if result.status_code in (401, 403):
        raise EmailConfigError(f"Mailjet rejected the API credentials ({result.status_code})")
    if result.status_code != 200:
        raise EmailSendError(f"Mailjet send failed ({result.status_code}): {result.text[:300]}")


def send_verification_email(to_email: str, first_name: str, last_name: str, summary: dict) -> None:
    send_raw(
        to_email,
        "BHT Youth Group Volunteer Hours Verification",
        _build_text_body(first_name, last_name, summary),
        _build_html_body(first_name, last_name, summary),
    )


def _when_line(event: dict) -> str:
    when = event["date"]
    try:
        when = datetime.strptime(event["date"], "%Y-%m-%d").strftime("%B %-d, %Y")
    except ValueError:
        pass
    if event.get("start_time"):
        try:
            start = datetime.strptime(event["start_time"], "%H:%M").strftime("%-I:%M %p")
            when += f" at {start}"
        except ValueError:
            pass
    return when


def build_promotion_email(name: str, event: dict) -> tuple[str, str, str]:
    """Subject, text body, and HTML body for a waitlist-promotion notice."""
    first_name = name.split()[0] if name.strip() else "there"
    when = _when_line(event)
    where = f" at {event['location']}" if event.get("location") else ""
    calendar_url = gcal.gcal_url(
        event["event_name"], event["date"], event.get("start_time", ""),
        event.get("end_time", ""), event.get("location", ""),
    )
    subject = f"You're in! A spot opened up for {event['event_name']}"
    text = "\n".join(
        [
            f"Namaste {first_name},",
            "",
            f"Good news — a spot opened up and you've been moved off the waitlist. "
            f"You're now confirmed for {event['event_name']} on {when}{where}.",
            "",
            f"Add it to your calendar: {calendar_url}",
            "",
            "If you can no longer attend, please reply to this email so we can "
            "offer the spot to someone else.",
            "",
            "Best,",
            "BHT Youth Group Leads",
        ]
    )
    html_body = (
        '<div style="font-family: Arial, Helvetica, sans-serif; font-size: 14px; '
        'line-height: 1.6; color: #222;">'
        f"<p>Namaste {html.escape(first_name)},</p>"
        f"<p>Good news — a spot opened up and you've been moved off the waitlist. "
        f"You're now confirmed for <strong>{html.escape(event['event_name'])}</strong> "
        f"on {html.escape(when)}{html.escape(where)}.</p>"
        f'<p><a href="{html.escape(calendar_url)}" '
        'style="display: inline-block; padding: 9px 18px; background: #9e2814; '
        'color: #ffffff; text-decoration: none; border-radius: 999px; '
        'font-weight: bold;">Add to Google Calendar</a></p>'
        "<p>If you can no longer attend, please reply to this email so we can "
        "offer the spot to someone else.</p>"
        "<p>Best,<br>BHT Youth Group Leads</p>"
        "</div>"
    )
    return subject, text, html_body


def build_reminder_email(name: str, event: dict) -> tuple[str, str, str]:
    """Subject, text, and HTML for the 48-hour volunteer reminder."""
    first_name = name.split()[0] if name.strip() else "there"
    when = _when_line(event)
    where = f" at {event['location']}" if event.get("location") else ""
    subject = f"Reminder: you're volunteering at {event['event_name']} on {when}"
    text = "\n".join(
        [
            f"Namaste {first_name},",
            "",
            f"A quick reminder that you're volunteering at {event['event_name']} "
            f"on {when}{where}. See you there!",
            "",
            "If something has come up, cancellations this close to the event go "
            "through a lead — please reply to this email as soon as possible.",
            "",
            "Best,",
            "BHT Youth Group Leads",
        ]
    )
    html_body = (
        '<div style="font-family: Arial, Helvetica, sans-serif; font-size: 14px; '
        'line-height: 1.6; color: #222;">'
        f"<p>Namaste {html.escape(first_name)},</p>"
        f"<p>A quick reminder that you're volunteering at "
        f"<strong>{html.escape(event['event_name'])}</strong> on {html.escape(when)}"
        f"{html.escape(where)}. See you there!</p>"
        "<p>If something has come up, cancellations this close to the event go "
        "through a lead — please reply to this email as soon as possible.</p>"
        "<p>Best,<br>BHT Youth Group Leads</p>"
        "</div>"
    )
    return subject, text, html_body


def build_cancellation_email(name: str, event: dict, reason: str) -> tuple[str, str, str]:
    """Subject, text, and HTML for an event-cancellation notice sent to everyone
    signed up. The lead's typed reason fills the 'Reason:' section."""
    first_name = name.split()[0] if name.strip() else "there"
    when = _when_line(event)
    where = f" at {event['location']}" if event.get("location") else ""
    reason = reason.strip()
    subject = f"Cancelled: {event['event_name']} on {when}"
    text = "\n".join(
        [
            f"Namaste {first_name},",
            "",
            f"We're sorry to let you know that {event['event_name']} on {when}{where} "
            f"has been cancelled. You do not need to do anything — your signup has been "
            f"noted as cancelled.",
            "",
            f"Reason: {reason}",
            "",
            "We're sorry for any inconvenience, and we hope to see you at a future event. "
            "Please email us with any questions.",
            "",
            "Best,",
            "BHT Youth Group Leads",
        ]
    )
    html_body = (
        '<div style="font-family: Arial, Helvetica, sans-serif; font-size: 14px; '
        'line-height: 1.6; color: #222;">'
        f"<p>Namaste {html.escape(first_name)},</p>"
        f"<p>We're sorry to let you know that "
        f"<strong>{html.escape(event['event_name'])}</strong> on {html.escape(when)}"
        f"{html.escape(where)} has been cancelled. You do not need to do anything — "
        f"your signup has been noted as cancelled.</p>"
        f"<p><strong>Reason:</strong> {html.escape(reason)}</p>"
        "<p>We're sorry for any inconvenience, and we hope to see you at a future event. "
        "Please email us with any questions.</p>"
        "<p>Best,<br>BHT Youth Group Leads</p>"
        "</div>"
    )
    return subject, text, html_body


def send_or_queue(to_email: str, subject: str, text_body: str, html_body: str = "") -> None:
    """Best-effort send; on any failure, queue for retry tomorrow. Never raises."""
    try:
        send_raw(to_email, subject, text_body, html_body)
        logger.info("Email sent to %s: %s", to_email, subject)
    except Exception as e:
        retry_at = (datetime.now() + RETRY_DELAY).isoformat(timespec="seconds")
        try:
            events.queue_email(to_email, subject, text_body, html_body, retry_at)
            logger.warning(
                "Email to %s failed (%s) — queued for retry at %s", to_email, e, retry_at
            )
        except Exception:
            logger.exception("Email to %s failed AND could not be queued", to_email)


def process_email_queue() -> None:
    """One pass over due queued emails. Called by the background worker."""
    for item in events.due_queued_emails():
        try:
            send_raw(item["to_email"], item["subject"], item["text_body"], item["html_body"])
            events.mark_email_sent(item["id"])
            logger.info("Queued email %s sent to %s", item["id"], item["to_email"])
        except Exception as e:
            retry_at = (datetime.now() + RETRY_DELAY).isoformat(timespec="seconds")
            events.mark_email_failed(item["id"], str(e), retry_at)
            logger.warning(
                "Queued email %s to %s failed again (attempt %s): %s",
                item["id"], item["to_email"], item["attempts"] + 1, e,
            )
