"""Prefilled add-to-Google-Calendar links (no OAuth, no API).

The render?action=TEMPLATE URL opens Google Calendar's "new event" page with
everything filled in — the volunteer just clicks Save.
"""

from datetime import datetime, timedelta
from urllib.parse import urlencode

TIMEZONE = "America/New_York"
DEFAULT_DURATION = timedelta(hours=2)

_BASE = "https://calendar.google.com/calendar/render"


def gcal_url(
    name: str,
    date: str,
    start_time: str = "",
    end_time: str = "",
    location: str = "",
    description: str = "",
) -> str:
    details = (description + "\n\n" if description else "") + (
        "Signed up via the BHT Volunteer Portal."
    )
    params = {"action": "TEMPLATE", "text": name, "details": details}
    if location:
        params["location"] = location

    try:
        day = datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        return f"{_BASE}?{urlencode(params)}"

    start = None
    if start_time:
        try:
            start = datetime.strptime(f"{date} {start_time}", "%Y-%m-%d %H:%M")
        except ValueError:
            start = None

    if start is None:
        # All-day event: end date is exclusive.
        next_day = day + timedelta(days=1)
        params["dates"] = f"{day:%Y%m%d}/{next_day:%Y%m%d}"
    else:
        end = None
        if end_time:
            try:
                end = datetime.strptime(f"{date} {end_time}", "%Y-%m-%d %H:%M")
            except ValueError:
                end = None
        if end is None or end <= start:
            end = start + DEFAULT_DURATION
        params["dates"] = f"{start:%Y%m%dT%H%M%S}/{end:%Y%m%dT%H%M%S}"
        params["ctz"] = TIMEZONE

    return f"{_BASE}?{urlencode(params)}"
