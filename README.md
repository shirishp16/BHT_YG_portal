# BHT Youth Group Volunteer Portal

A small web app for the Bharatiya Hindu Temple (BHT) Youth Group that lets volunteers
track their service hours, sign up for events, and get an official verification email of
their completed hours. Leads run the events; parents can link their kids and follow along.

## What it does

- **Google sign-in** — everyone logs in with their Google account.
- **Volunteer hours** — reads each volunteer's records from a Google Sheet and can email an
  official hours-verification summary on request.
- **Events & signups** — volunteers sign up for events (with a waitlist that auto-promotes as
  spots open up); leads create, edit, and manage rosters.
- **Leads** — a fixed admin manages the list of leads. Leads get their own event spots and can
  remove or promote signups.
- **Parent accounts** — parents link their children's volunteer emails and see their upcoming
  signups and hours.
- **Automated emails** — waitlist promotions, 48-hour event reminders, hours verification, and
  **event cancellations** (see below). Sending is best-effort and retries on failure.
- **Waivers** — a signed waiver (valid one year) is required before signing up.

### Event cancellation

A lead can cancel an event from its **Edit** dialog by typing a reason. The event stays visible
marked **Cancelled**, new signups are blocked, and everyone signed up — confirmed volunteers/leads
and the waitlist — is emailed the cancellation with that reason in a "Reason:" section. Cancelled
events are skipped by reminders and waitlist auto-promotion.

## Tech stack

- **Backend:** [FastAPI](https://fastapi.tiangolo.com/) (Python), served by Uvicorn
- **Templates:** Jinja2 · **Frontend:** plain HTML/CSS/JS (no build step)
- **Storage:** SQLite (`events.db`) for events, signups, leads, users, waivers, and the email queue
- **Integrations:** Google OAuth (login), Google Sheets (hours), Mailjet (email)

## Project layout

```
app/
  main.py       FastAPI app: routes, auth, background worker
  events.py     SQLite data layer (events, signups, leads, users, waivers, email queue)
  emailer.py    Mailjet sends + email builders (verification, reminder, promotion, cancellation)
  sheets.py     Google Sheets reads for volunteer hours
  gcal.py       "Add to Google Calendar" link builder
  config.py     Loads settings from .env
  templates/    Jinja2 pages (login, dashboard, events, waiver, ...)
static/         styles.css and logo
requirements.txt
```

## Running locally

Requires **Python 3.11+**.

```bash
# 1. Create/activate a virtualenv and install deps
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

# 2. Create a .env in the project root (see below)

# 3. Start the server
uvicorn app.main:app --reload --port 8000
```

Then open **http://localhost:8000**. You'll be redirected to Google sign-in.

> Note: while the Google OAuth consent screen is in Testing mode, each email that signs in must be
> added as a test user in the Google Cloud Console (APIs & Services → OAuth consent screen), or
> Google blocks the login.

### Environment (`.env`)

Create a `.env` file in the project root (it is git-ignored). Required:

```
GOOGLE_CLIENT_ID=...
GOOGLE_CLIENT_SECRET=...
OAUTH_REDIRECT_URI=http://localhost:8000/auth/callback
GOOGLE_SHEET_ID=...
GOOGLE_SERVICE_ACCOUNT_FILE=your-service-account.json   # path relative to project root
SESSION_SECRET=...            # any long random string
ADMIN_EMAIL=admin@example.com # the single admin who manages leads
LEAD_EMAILS=lead1@example.com,lead2@example.com   # optional seed list
```

Optional — email sending (the app boots without these; email features report "not configured"
until all four are set):

```
MJ_APIKEY_PUBLIC=...
MJ_APIKEY_PRIVATE=...
MAILJET_SENDER_EMAIL=...   # must be a Mailjet-verified sender
MAILJET_SENDER_NAME=...
```

Secrets (`.env`, service-account and client-secret JSON files) and the local `events.db` are
excluded from version control via `.gitignore`.
