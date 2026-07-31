# BHT Youth Group Volunteer Portal

A web app for the Bharatiya Hindu Temple (BHT) Youth Group. Volunteers track their service hours and
sign up for events, leads run those events, and parents follow their kids' participation — all behind
a Google sign-in, so there are no extra passwords to remember.

## What you can do

**If you're a volunteer**

- **Sign in with Google** — no separate account to create. You stay signed in for 60 days.
- **Sign the waiver** once a year (see below) before you can sign up for anything.
- **See your hours** — a running total and every event you've helped at, pulled straight from the
  check-in sheet the leads keep.
- **Email yourself an official hours verification** — a summary with your full name, total hours, and
  the events you attended, in a form you can hand to a school or scholarship program as proof of
  service.
- **Browse events grouped by month**, each showing who's leading, who's signed up, and who's waiting.
  There's a separate page for past events covering the last 3 months, so you can look back at what
  the group has been doing.
- **Sign up for events**, or **join the waitlist** if one is already full.
- **Add any event to your Google Calendar** with one click.
- **Cancel your own signup** up to 48 hours before the event.

**If you're a parent**

- **Link your children** by the email they check in with. The link only works if that email actually
  appears in the volunteer records, so you can't follow someone else's child by mistake.
- **See each child's hours and upcoming signups** on your dashboard. Links can be removed anytime.
- Parent accounts are view-only — they follow along but don't take event spots.

**If you're a lead or the admin**

- **Plan a monthly release.** Draft a whole month of events at once — for any month ahead — on a
  leads-only Releases page. Drafts are invisible to volunteers until you hit **Publish**, which makes
  that month's events live all together. You can have several months in progress at the same time.
- **Create, edit, and delete events** — name, date, time, location, description, and separate
  capacities for volunteers, leads, and the waitlist. Creating from the Events page publishes right
  away, for when you need to add a one-off to a month that's already out.
- **Manage each roster** — remove anyone, or pull someone up from the waitlist early.
- **Cancel an event with a reason.** It's marked *Cancelled*, new signups stop, and everyone signed
  up — waitlist included — is emailed the reason.
- **The admin manages the leads list.** There's exactly one admin, fixed in the app's settings, and
  nothing done in the app can change who that is.

## How the rules work

**The waiver.** Every volunteer signs the *Release and Waiver of Liability for Minors* before taking
part. Because volunteers are minors, **both the volunteer and a parent/guardian sign it**, in one
sitting, along with a phone number. It also includes an optional media-consent choice — whether BHT
may use photos or recordings of the volunteer in temple publications and social media. That choice is
entirely voluntary and does not affect whether someone can volunteer. Signing is done by typing full
legal names, with a checkbox acknowledging that a typed signature counts the same as a handwritten
one. A waiver is good for one year, and no one can sign up for an event without a valid one.

**One event a month.** A volunteer can hold **1 confirmed event plus 1 waitlist spot per calendar
month**, so opportunities spread across the whole group instead of going to whoever refreshes the page
fastest. A few details worth knowing:

- Cancelling a signup frees the slot right away — you can immediately take a different event that month.
- An event that gets cancelled doesn't count against anyone.
- Getting pulled off a waitlist is never blocked by the limit; that's the whole point of the waitlist.
- Leads are exempt, since they run the events and are often needed at several.

**Waitlists.** If an event is full, you can join its waitlist. Starting **4 days before the event**,
any spot that opens up is filled automatically from the waitlist in signup order, and the person is
emailed to let them know. Leaving a waitlist is always allowed, with no deadline.

**Cancelling.** Volunteers cancel themselves up to **48 hours** before an event. Inside 48 hours a
lead has to do it, so the person running the event isn't surprised by a no-show — just email the leads.

**Emails you might get.** Hours verifications you request yourself, a notice when the waitlist moves
you into a spot, a reminder 48 hours before an event you're signed up for, and a cancellation notice
if an event is called off. Publishing a month does not send an email.

**Looking back.** The past-events page covers the last 3 months. Older events are only dropped from
that page — nothing is deleted, and your hours record is kept in the temple's check-in sheet
regardless.

---

## Technical

Everything below is for developers. **Architecture, data model, and feature walkthroughs live in
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).**

### Stack

- **Backend:** [FastAPI](https://fastapi.tiangolo.com/) (Python 3.11+), served by Uvicorn
- **Frontend:** Jinja2 templates with plain HTML/CSS/JS — server-rendered, no build step
- **Storage:** SQLite (`events.db`) for events, signups, leads, users, waivers, and the email queue
- **Integrations:** Google OAuth (login), Google Sheets (hours), Mailjet (email)

### Project layout

```
app/
  main.py       FastAPI app: routes, auth, background worker
  events.py     SQLite data layer (events, signups, leads, users, waivers, email queue)
  emailer.py    Mailjet sends + email builders (verification, reminder, promotion, cancellation)
  sheets.py     Google Sheets reads for volunteer hours
  gcal.py       "Add to Google Calendar" link builder
  config.py     Loads settings from .env
  templates/    Jinja2 pages (login, dashboard, events, waiver, ...)
docs/
  ARCHITECTURE.md   Technical deep dive
static/         styles.css and logo
requirements.txt
```

### Running locally

Requires **Python 3.11+**.

```bash
# 1. Create a virtualenv and install deps
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

# 2. Create a .env in the project root (see below)

# 3. Start the server
./venv/bin/uvicorn app.main:app --reload --port 8000
```

Then open **http://localhost:8000**. You'll be redirected to Google sign-in.

> Call `uvicorn` through `./venv/bin/` (or activate the virtualenv *before* running it). Invoking a
> system-wide `uvicorn` loads the system Python, which doesn't have the dependencies — it fails with
> `ModuleNotFoundError: No module named 'mailjet_rest'`.

> While the Google OAuth consent screen is in Testing mode, each email that signs in must be added as
> a test user in the Google Cloud Console (APIs & Services → OAuth consent screen), or Google blocks
> the login with `access_denied`.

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

Optional — email sending. The app boots without these; email features report "not configured" until
all four are set:

```
MJ_APIKEY_PUBLIC=...
MJ_APIKEY_PRIVATE=...
MAILJET_SENDER_EMAIL=...   # must be a Mailjet-verified sender
MAILJET_SENDER_NAME=...
```

Set `ENV=production` to switch session cookies to HTTPS-only.

Secrets (`.env`, service-account and client-secret JSON files) and the local `events.db` are excluded
from version control via `.gitignore`.
