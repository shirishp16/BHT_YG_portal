"""App configuration, loaded from .env at the project root.

NOTE: While the Google OAuth consent screen is in Testing mode, every person
who signs in (including you, locally) must be added as a test user under
APIs & Services > OAuth consent screen in the Google Cloud Console —
otherwise Google blocks the login with "access_denied".
"""

import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent

load_dotenv(PROJECT_ROOT / ".env")


def _require(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name} (set it in .env)")
    return value


ENV = os.getenv("ENV", "local")

GOOGLE_CLIENT_ID = _require("GOOGLE_CLIENT_ID")
GOOGLE_CLIENT_SECRET = _require("GOOGLE_CLIENT_SECRET")
OAUTH_REDIRECT_URI = _require("OAUTH_REDIRECT_URI")

GOOGLE_SHEET_ID = _require("GOOGLE_SHEET_ID")
SHEET_RANGE = "'Form Responses 1'!A:F"

SERVICE_ACCOUNT_FILE = PROJECT_ROOT / _require("GOOGLE_SERVICE_ACCOUNT_FILE")
if not SERVICE_ACCOUNT_FILE.exists():
    raise RuntimeError(f"Service account key file not found: {SERVICE_ACCOUNT_FILE}")

EVENTS_DB_PATH = PROJECT_ROOT / "events.db"

# The one fixed administrator. Only this email can edit the leads list, and
# no edit to that list can ever change it — admin status lives here in .env,
# completely separate from the leads table. The admin always counts as a lead.
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "").strip().lower()

# Seed emails for the leads table (used once, on first startup after this
# feature; the live list is managed in the UI by the admin afterwards).
LEAD_EMAILS = {
    e.strip().lower() for e in os.getenv("LEAD_EMAILS", "").split(",") if e.strip()
}

SESSION_SECRET = _require("SESSION_SECRET")
SESSION_MAX_AGE_SECONDS = 60 * 60 * 24 * 60  # 60 days

# Secure (HTTPS-only) cookies in production; localhost runs over plain HTTP.
COOKIE_SECURE = ENV == "production"

# Mailjet (verification emails). Optional — the app boots without these, and the
# email feature returns a clear "not configured" error until they're all set.
# NOTE: MAILJET_SENDER_EMAIL must be validated in Mailjet before it can send:
# Account Settings > Sender addresses & domains > add the address, then confirm
# the verification link Mailjet emails to it.
MJ_APIKEY_PUBLIC = os.getenv("MJ_APIKEY_PUBLIC", "")
MJ_APIKEY_PRIVATE = os.getenv("MJ_APIKEY_PRIVATE", "")
MAILJET_SENDER_EMAIL = os.getenv("MAILJET_SENDER_EMAIL", "")
MAILJET_SENDER_NAME = os.getenv("MAILJET_SENDER_NAME", "")
