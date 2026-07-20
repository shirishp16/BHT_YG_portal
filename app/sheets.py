"""Read-only access to the volunteer check-in Google Sheet, plus per-email aggregation.

Sheet columns (A:F):
  A Timestamp | B Email | C Name (First, Last) | D Date | E Name of event | F Hours
"""

import time
from datetime import datetime

from google.oauth2 import service_account
from googleapiclient.discovery import build

from app import config

_SCOPES = ["https://www.googleapis.com/auth/spreadsheets.readonly"]

_CACHE_TTL_SECONDS = 60
_cache: dict = {"rows": None, "fetched_at": 0.0}

_service = None


def _sheets_service():
    global _service
    if _service is None:
        credentials = service_account.Credentials.from_service_account_file(
            str(config.SERVICE_ACCOUNT_FILE), scopes=_SCOPES
        )
        _service = build("sheets", "v4", credentials=credentials, cache_discovery=False)
    return _service


def fetch_rows(force: bool = False) -> list[list[str]]:
    """All data rows (header excluded), cached briefly so refreshes don't hammer the API."""
    now = time.monotonic()
    if not force and _cache["rows"] is not None and now - _cache["fetched_at"] < _CACHE_TTL_SECONDS:
        return _cache["rows"]

    result = (
        _sheets_service()
        .spreadsheets()
        .values()
        .get(spreadsheetId=config.GOOGLE_SHEET_ID, range=config.SHEET_RANGE)
        .execute()
    )
    values = result.get("values", [])
    rows = values[1:] if values else []
    _cache["rows"] = rows
    _cache["fetched_at"] = now
    return rows


def _parse_hours(raw: str) -> float | None:
    try:
        hours = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return hours if hours >= 0 else None


def _parse_date(raw: str) -> datetime | None:
    raw = (raw or "").strip()
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def _col(row: list[str], index: int) -> str:
    return row[index].strip() if len(row) > index and row[index] else ""


def volunteer_summary(email: str) -> dict:
    """Aggregate volunteer records for one email (case-insensitive match)."""
    email_key = email.strip().lower()
    name = ""
    total_hours = 0.0
    record_count = 0
    events: dict[str, dict] = {}

    for row in fetch_rows():
        if _col(row, 1).lower() != email_key:
            continue
        record_count += 1
        if not name:
            name = _col(row, 2)

        hours = _parse_hours(_col(row, 5))
        if hours is None:
            continue

        event_name = _col(row, 4) or "Unspecified event"
        date_str = _col(row, 3)
        entry = events.setdefault(
            event_name, {"event": event_name, "hours": 0.0, "dates": [], "latest": None}
        )
        entry["hours"] += hours
        total_hours += hours
        if date_str:
            entry["dates"].append(date_str)
        parsed = _parse_date(date_str)
        if parsed and (entry["latest"] is None or parsed > entry["latest"]):
            entry["latest"] = parsed

    event_list = sorted(
        events.values(), key=lambda e: e["latest"] or datetime.min, reverse=True
    )
    for entry in event_list:
        entry.pop("latest")
        entry["hours"] = round(entry["hours"], 2)

    return {
        "email": email,
        "name": name,
        "total_hours": round(total_hours, 2),
        "events": event_list,
        "record_count": record_count,
    }
