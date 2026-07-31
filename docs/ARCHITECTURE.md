# Architecture

Technical companion to the [README](../README.md). Covers how the app is put together, the data
model, and walkthroughs of the parts with non-obvious design decisions.

## Overview

A server-rendered FastAPI app. There is no SPA, no bundler, and no build step: every page is a Jinja2
template, and interactive bits are small inline `<script>` blocks that `fetch()` JSON back to the same
app. Styling is one hand-written `static/styles.css`.

The whole thing runs as a single Uvicorn process with SQLite on local disk — deliberately, for one
temple youth group's worth of traffic. That choice is what makes the concurrency story below simple
enough to reason about (one writer, one lock) and is also the main thing that would have to change to
scale out.

Every I/O library in use is synchronous (`sqlite3`, `google-api-python-client`, `mailjet_rest`), so
the convention throughout is that data-layer functions stay sync and route handlers wrap them in
`run_in_threadpool`. This is stated at the top of [`events.py`](../app/events.py) and
[`emailer.py`](../app/emailer.py), and it's the one rule to follow when adding code.

### Module map

| Module | Responsibility |
| --- | --- |
| [`app/main.py`](../app/main.py) | FastAPI app: every route, Google OAuth, session/role gates, pydantic request models, the background worker |
| [`app/events.py`](../app/events.py) | The entire SQLite data layer — schema, migrations, and all queries. No routes, no HTTP |
| [`app/emailer.py`](../app/emailer.py) | Mailjet client, the four email builders (text + HTML), send-or-queue, and queue retries |
| [`app/sheets.py`](../app/sheets.py) | Read-only Google Sheets access and per-volunteer aggregation |
| [`app/gcal.py`](../app/gcal.py) | Builds "Add to Google Calendar" URLs |
| [`app/config.py`](../app/config.py) | Loads and validates `.env`; fails fast on missing required vars |

## Data model

Seven tables, all created in `init_db()` ([events.py:61](../app/events.py#L61)). SQLite has no date
type, so **all dates are `TEXT` in `YYYY-MM-DD` and times are `TEXT` in 24-hour `HH:MM`**. That's a
deliberate choice: ISO strings sort lexicographically, so `date >= ?` filters upcoming events,
`ORDER BY date` works, and `substr(date, 1, 7)` yields a `YYYY-MM` month key with no parsing anywhere
in SQL.

**`events`** — `id`, `name`, `date`, `description`, `location`, `start_time`, `end_time`,
`total_slots`, `lead_slots`, `waitlist_slots`, `reminder_sent_at`, `cancelled_at`, `cancel_reason`,
`published_at`, `created_by`, `created_at`.
Three independent capacity pools per event. Cancellation is a soft delete: `cancelled_at` is set and
`cancel_reason` records the lead's explanation, so the event stays visible with its roster intact.
`published_at` is the release state — empty means draft. See
[Monthly releases](#monthly-releases).

**`signups`** — `id`, `event_id`, `email`, `name`, `role` (`volunteer` | `lead`), `status`
(`confirmed` | `waitlist`), `created_at`.
One row per person per event. `role` decides which capacity pool the row occupies. **There is no
waitlist table** — the waitlist is just `status = 'waitlist'` ordered by `created_at`, which makes
queue position nothing more than a list index and makes promotion a one-column `UPDATE`.

**`users`** — `email` (PK), `account_type` (`volunteer` | `parent`), `created_at`.

**`leads`** — `email` (PK), `added_by`, `added_at`. Seeded once from `LEAD_EMAILS`, managed in-app
afterwards.

**`parent_children`** — `id`, `parent_email`, `child_email`, `created_at`, `UNIQUE(parent_email, child_email)`.

**`waivers`** — `id`, `email`, `signature`, `signed_date`, `signed_at`, `volunteer_signature`,
`guardian_signature`, `phone`, `media_consent` (`grant` | `deny`), `esign_ack`.
**Append-only.** Re-signing next year inserts another row; `waiver_valid()` reads the most recent
`signed_at` and checks it's under 365 days old. Nothing is ever updated or deleted, which is what you
want from a signed legal record. `signature` is the original single-signature column, kept in sync
with `volunteer_signature` so older reads still work.

**`email_queue`** — `id`, `to_email`, `subject`, `text_body`, `html_body`, `attempts`,
`next_attempt_at`, `last_error`, `created_at`. See [Email that survives an outage](#email-that-survives-an-outage).

### Two invariants worth stating

- **Remaining spots are never stored.** They're always computed as pool size − `COUNT(*)` of signups
  in that pool. There is no counter to drift out of sync, and no repair job.
- **Cancelling a signup deletes the row.** Combined with the above, every derived number — spots left,
  waitlist position, monthly usage — self-heals immediately with zero bookkeeping.

### Migrations

There is no Alembic. `init_db()` runs `CREATE TABLE IF NOT EXISTS` for a fresh database, then a
`PRAGMA table_info(...)` → conditional `ALTER TABLE ... ADD COLUMN` block
([events.py:141-198](../app/events.py#L141)) to bring an existing one forward. It runs at import time,
every boot, and is idempotent.

The constraint this imposes: SQLite can only add a `NOT NULL` column if it carries a non-null default,
and it can't drop, rename, or re-constrain one at all — so **every migration here is additive**.
Anything else needs a manual table rebuild. New columns follow the existing pattern of
`NOT NULL DEFAULT ''` (or `0`).

## Authorization model

Two **orthogonal** axes, which is the thing that's easiest to get wrong when reading this code:

- **Account type** — `volunteer` or `parent`, stored in `users`, chosen at `/choose-account` and
  switchable anytime. This decides whether you can *take a spot*. Parents get a 403 on signup and
  cancel-signup.
- **Privilege** — admin, lead, or neither. This decides whether you can *run things*.

The admin is a single email pinned in `.env` and checked directly
([main.py:128](../app/main.py#L128)) — deliberately **outside** the `leads` table, so no edit to that
table, accidental or otherwise, can lock the admin out or promote someone to admin. The admin always
counts as a lead ([config.py:41-44](../app/config.py#L41)).

**OAuth scopes** are `openid email profile` ([main.py:120](../app/main.py#L120)) — that *is* name and
email. `profile` is the scope that returns the display name, and Google has no narrower one; both are
non-sensitive and need no app verification. Nothing further to minimize here. (Google Sheets access
is unrelated: a separate service account holding `spreadsheets.readonly`, never the user's grant.)

Every authenticated page runs the same gate chain, in order:

```
session email? → account type chosen? → valid waiver? → render
     ↓ no             ↓ no                   ↓ no
  /login        /choose-account            /waiver
```

`/past-events` deliberately skips the waiver gate, so someone who hasn't signed yet can still see what
the group has been doing.

## Feature walkthroughs

### Signing up without overselling

`add_signup` ([events.py:791](../app/events.py#L791)) is the one place a spot can be claimed, and the
whole function body is one transaction opened with `BEGIN IMMEDIATE`:

```python
conn.execute("BEGIN IMMEDIATE")   # take the write lock BEFORE reading
```

That's the important line. SQLite's default deferred transaction takes a read lock first and upgrades
on write — so two simultaneous requests could both read "1 spot left", both decide it's fine, and both
insert. `BEGIN IMMEDIATE` acquires the write lock up front, so the second request blocks until the
first commits and then re-reads the real count.

Inside that lock, in order: event exists → not cancelled → not already signed up → monthly limit →
pool capacity. Each failure raises a subclass of `EventsError` whose message is user-facing; the route
catches `EventsError` and returns it as `{"error": ...}` with a 400, and the page shows it verbatim.

### The monthly limit

`_check_monthly_limit` ([events.py:758](../app/events.py#L758)) enforces
`MAX_CONFIRMED_PER_MONTH = 1` and `MAX_WAITLIST_PER_MONTH = 1` with a single count:

```sql
SELECT COUNT(*) FROM signups s JOIN events e ON e.id = s.event_id
WHERE s.email = ? AND s.status = ? AND s.role != 'lead'
  AND substr(e.date, 1, 7) = ? AND e.cancelled_at = ''
```

Three decisions are encoded here:

- **Counting live rows, not a stored per-month counter.** Cancelling deletes the signup row, so the
  count drops on its own. A counter would need decrementing on cancel, on lead-removal, on event
  deletion, and on event cancellation — four places to get wrong.
- **`e.cancelled_at = ''`** — a cancelled event doesn't burn anyone's monthly slot.
- **`s.role != 'lead'`** — leads are exempt, because they run the events.

It's called from inside `add_signup`'s existing lock, so the check is as race-safe as the capacity
check next to it. Note what it deliberately does *not* gate: promotion. Someone with a confirmed event
who also holds a waitlist spot can be promoted into a second confirmed event that month — blocking
that would make the second half of "1 event + 1 waitlist" meaningless.

### Monthly releases

Leads plan a month of events as drafts and publish them together. The whole feature is **one nullable
timestamp** — `events.published_at`, empty for a draft — and no new table.

A "release" is not a stored entity: it's *the set of drafts sharing a `YYYY-MM`*, which the
`substr(date, 1, 7)` month key already expresses and `_group_by_month` already renders. Modelling it
as a `releases` table would have meant a foreign key, an orphan-cleanup path, and a second source of
truth about which month an event belongs to — the date already answers that. Publishing is therefore
a bulk update rather than a row transition:

```sql
UPDATE events SET published_at = ? WHERE substr(date,1,7) = ? AND published_at = ''
```

`publish_month` ([events.py:626](../app/events.py#L626)) returns `cur.rowcount`, and the
`published_at = ''` predicate makes a double-submit publish nothing — the same
idempotency-in-the-`WHERE` trick as `cancel_event`. The route turns `rowcount == 0` into a 400 so a
stale page can't silently no-op.

**The migration backfill is the one sharp edge.** Every event that predates this feature was already
visible, so the new column has to be backfilled — but only once:

```python
if "published_at" not in event_cols:
    conn.execute("ALTER TABLE events ADD COLUMN published_at TEXT NOT NULL DEFAULT ''")
    conn.execute("UPDATE events SET published_at = created_at")   # INSIDE the guard
```

`init_db()` runs on every boot. Move that `UPDATE` one level out and it publishes every live draft,
every restart.

**Visibility** is enforced in the data layer, not the templates: `list_upcoming`, `list_past`,
`events_in_promotion_window`, and `events_needing_reminder` all filter `published_at != ''`, and
`list_drafts` is the inverse. `add_signup` refuses a draft outright — drafts are never linked
anywhere, but event ids are sequential and guessable, so the API needs its own no.

Publishing is deliberately one-way. There's no unpublish, because a volunteer may have taken a spot
within seconds of the month going live; deleting an individual event is still available.

### Past-event retention

`list_past` ([events.py:585](../app/events.py#L585)) bounds its query on both sides —
`date < today AND date >= cutoff`, where the cutoff is `PAST_EVENT_RETENTION` (90 days) back. Old
events are filtered out of the page and nothing else: no background job, no deletion path, rosters
intact in the database forever. Volunteer *hours* live in the Google Sheet regardless, so the page
window has no bearing on anyone's record.

### Waitlist auto-promotion

`PROMOTION_WINDOW` is 4 days ([events.py:22](../app/events.py#L22)), and the delay is the feature, not
a limitation. Promoting the instant a spot opens would hand every freed spot to whoever waitlisted
first, months in advance — the opposite of what the monthly limit is for. Waiting until 4 days out
means spots free up close enough to the event that they go to people who can actually still come.

`auto_promote` ([events.py:424](../app/events.py#L424)) runs in a `BEGIN IMMEDIATE` transaction,
computes free capacity per pool from live counts, then walks the waitlist in `created_at` order. An
entry whose pool is full is **skipped rather than blocking the queue**, so a waitlisted lead with no
open lead spot doesn't stall the volunteers behind them. It returns the promoted people with the event
fields the notification email needs, so the caller can email without a second query.

Three things trigger it:

1. The hourly background worker, for every event inside the 4-day window.
2. `_auto_promote_and_notify` ([main.py:31](../app/main.py#L31)) after any mutation that could free a
   spot — an edit that raises capacity, a cancellation, a lead removing someone. It's fire-and-forget
   and swallows its own exceptions, so a promotion or email failure can never break the request that
   triggered it.
3. A lead promoting someone by hand, which ignores the window entirely.

### Email that survives an outage

`send_or_queue` ([emailer.py:266](../app/emailer.py#L266)) **never raises**. If Mailjet is down, the
message goes into `email_queue` with `next_attempt_at` 24 hours out, and the caller carries on — a
volunteer's signup is not going to fail because an email provider is having a bad afternoon.

`process_email_queue` ([emailer.py:282](../app/emailer.py#L282)) runs on every hourly worker pass,
sends everything due, and reschedules failures another 24 hours out with the error recorded in
`last_error`. `mark_email_failed` gives up and deletes the row after `max_attempts` (7), so a
permanently bad address doesn't retry forever.

Mailjet config is optional: with the four env vars unset the app boots normally and email-sending
routes return a clear "not configured" error instead of crashing.

### The background worker

One `while True` loop ([main.py:40](../app/main.py#L40)), started from the FastAPI lifespan context
and cancelled on shutdown. Each pass, every `WORKER_INTERVAL_SECONDS` (3600):

1. Auto-promote waitlists for events inside the 4-day window.
2. Send 48-hour reminders for events that need them, then stamp `reminder_sent_at` so they go out
   exactly once.
3. Retry due queued emails.

The entire pass is wrapped in `try/except Exception` with a logged traceback, so one bad event or one
API error never kills the loop — it just waits an hour and tries again.

**Limitation, stated honestly:** the worker lives in the app process, so this design assumes a single
process. Run two Uvicorn workers and you get duplicate reminder attempts racing on the same
`reminder_sent_at`. Moving to multiple processes means moving the worker out (a separate process, or
a cron entry hitting an internal endpoint).

### Hours from a Google Sheet

Volunteer hours aren't in SQLite at all — they live in the Google Form responses sheet the leads
already maintain, and the app is a read-only consumer. `sheets.py` reads columns `A:F`
(timestamp, email, name, date, event, hours) through a service account.

`fetch_rows` ([sheets.py:33](../app/sheets.py#L33)) caches the whole sheet for 60 seconds, since a
dashboard load and an email request in the same minute would otherwise be two API calls for identical
data. `volunteer_summary` filters case-insensitively by email, tolerates three date formats
(`%m/%d/%Y`, `%m/%d/%y`, `%Y-%m-%d`) and skips unparseable hour values rather than failing, then
groups by event name and sorts by most recent — because the input is a human-filled form and will
contain typos.

### The waiver flow

1. **Gate.** `GET /waiver` ([main.py:253](../app/main.py#L253)) redirects to `/choose-account` if no
   account type is set, and to `/dashboard` if a valid waiver already exists — so the form can't be
   submitted twice.
2. **Render.** [`waiver.html`](../app/templates/waiver.html) shows the full *Release and Waiver of
   Liability for Minors*. The blanks in the opening paragraph (day, month, year, volunteer name,
   guardian name) are `<span>`s that inline JS fills live as the user types below, prefilled from
   today's date. The two media-consent checkboxes are made mutually exclusive client-side.
3. **Validate.** `WaiverBody` ([main.py:277](../app/main.py#L277)) re-checks everything server-side:
   signatures are `.strip()`ed *before* the length check, `media_consent` is a `Literal["grant", "deny"]`
   so exactly one value gets through regardless of what the checkboxes did, phone is reduced to digits
   and must be 10–15, and `esign_ack` must be true.
4. **Store.** One append-only row.

Supporting this, `_validation_error` ([main.py:104](../app/main.py#L104)) is a global
`RequestValidationError` handler that reshapes FastAPI's `{"detail": [...]}` into the
`{"error": "..."}` shape every page in this app already reads. Without it, a pydantic failure showed
the user a literal "undefined".

## Routes

| Method & path | Who |
| --- | --- |
| `GET /` `GET /login` `GET /auth/google` `GET /auth/callback` `POST /logout` | Public |
| `GET /choose-account` · `POST /account-type` | Signed in |
| `GET /waiver` · `POST /waiver` | Signed in, account type chosen |
| `GET /dashboard` | Signed in, waiver valid |
| `GET /dashboard-data` · `POST /request-verification-email` | Signed in (JSON; the page behind them is already gated) |
| `GET /children-data` · `POST /children` · `POST /children/remove` | Parent accounts |
| `GET /events` | Signed in, waiver valid |
| `GET /past-events` | Signed in (no waiver needed) |
| `GET /releases` · `POST /releases/{month}/publish` | Leads |
| `POST /events/{id}/signup` | Volunteer accounts, waiver valid |
| `POST /events/{id}/cancel-signup` | Volunteer accounts |
| `POST /events` · `POST /events/{id}/edit` · `POST /events/{id}/delete` · `POST /events/{id}/cancel` | Leads |
| `POST /events/{id}/promote-signup` · `POST /events/{id}/remove-signup` | Leads |
| `POST /leads` · `POST /leads/remove` | Admin only |

Page routes redirect when a gate fails; JSON routes return `{"error": ...}` with 401/403/400.

## Frontend conventions

- **One template, four views.** [`events.html`](../app/templates/events.html) renders the lead view and
  the volunteer view, upcoming and past, switched entirely by the `is_lead` / `is_admin` /
  `is_volunteer` / `past` flags the route passes in. A change to the event card lands in all four at
  once — which is why month grouping was a single edit.
- **The event dialog is a partial.** [`_event_dialog.html`](../app/templates/_event_dialog.html) holds
  the create/edit form and its JS, included by both the events and releases pages; a `draft_mode` flag
  decides whether submit sends `draft: true`. It also declares the shared `postJSON` helper, so the
  including page must not redeclare it.
- **Buttons wired by class.** Actions are bound generically (`.signup-btn`, `.waitlist-btn`,
  `.cancel-btn`, …) through a shared `wireAction` helper that posts JSON and, on a non-2xx response,
  drops `data.error` into `#page-error` and scrolls to it. New server-side errors surface in the UI
  with no JS changes.
- **Presentation is computed in Python.** `_decorate_events` ([main.py:457](../app/main.py#L457))
  attaches spots-left counts, pretty dates, cancel eligibility, and the calendar URL to each event
  before render; `_group_by_month` ([main.py:475](../app/main.py#L475)) buckets the already-sorted list
  into month groups in one pass. Templates stay logic-light.
- **Cache-busting.** `styles.css` is versioned by file mtime ([main.py:95-100](../app/main.py#L95)),
  because `StaticFiles` sends no `Cache-Control` and browsers were serving stale CSS.

## Known limitations & next steps

- **Single-process assumption.** The background worker is in-process (see above). Horizontal scaling
  means extracting it first.
- **SQLite.** Right for this scale and makes the locking model easy to verify; it's also the ceiling.
  A move to Postgres would mostly be `_connect()` and the `BEGIN IMMEDIATE` transactions.
- **No automated tests.** Verification today is manual against a copy of the database. The data layer
  is pure sync functions that read their path from `config.EVENTS_DB_PATH`, so pointing a test suite
  at a throwaway DB is a one-line patch — that's the highest-value thing to add next.
- **Waiver records are queryable but not exportable.** A PDF or CSV export for the temple's records is
  the obvious follow-up.
- **Publishing sends no announcement.** A "September events are live" email to all volunteer accounts
  is the natural next step for releases; `send_or_queue` and the `users` table already have what it
  needs.
