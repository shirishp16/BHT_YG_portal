"""SQLite storage for event signups.

Sync functions — callers wrap them in run_in_threadpool, same pattern as the
Sheets and Mailjet layers. Events carry two slot pools (volunteers + leads);
a signup row's role decides which pool it occupies. Remaining spots are always
computed from the pool size minus COUNT(signups in that pool), never stored.
"""

import sqlite3
from datetime import datetime, timedelta

from app import config

CANCEL_CUTOFF = timedelta(hours=48)

# Confirmed volunteers get a reminder email once the event is this close.
REMINDER_LEAD = timedelta(hours=48)

# Auto-promotion from the waitlist only starts this close to the event —
# kids sign up for a max of 1 event + 1 waitlist per month, so bumping earlier
# would defeat the everyone-gets-a-chance rule.
PROMOTION_WINDOW = timedelta(days=4)

# Per-calendar-month caps on what one volunteer may claim. Leads are exempt —
# they run the events and often need to be at several in a month.
MAX_CONFIRMED_PER_MONTH = 1
MAX_WAITLIST_PER_MONTH = 1

# How far back the past-events page reaches. Older events keep their rows (and
# their rosters) — they're only filtered out of the listing.
PAST_EVENT_RETENTION = timedelta(days=90)


class EventsError(Exception):
    """Base for expected event/signup failures; message is user-facing."""


class AlreadySignedUpError(EventsError):
    pass


class MonthlyLimitError(EventsError):
    pass


class EventFullError(EventsError):
    pass


class SlotsBelowSignupsError(EventsError):
    pass


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(config.EVENTS_DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db() -> None:
    with _connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                date TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                location TEXT NOT NULL DEFAULT '',
                start_time TEXT NOT NULL DEFAULT '',
                end_time TEXT NOT NULL DEFAULT '',
                total_slots INTEGER NOT NULL CHECK(total_slots >= 1),
                lead_slots INTEGER NOT NULL DEFAULT 1 CHECK(lead_slots >= 0),
                waitlist_slots INTEGER NOT NULL DEFAULT 0 CHECK(waitlist_slots >= 0),
                reminder_sent_at TEXT NOT NULL DEFAULT '',
                cancelled_at TEXT NOT NULL DEFAULT '',
                cancel_reason TEXT NOT NULL DEFAULT '',
                published_at TEXT NOT NULL DEFAULT '',
                created_by TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS signups (
                id INTEGER PRIMARY KEY,
                event_id INTEGER NOT NULL REFERENCES events(id),
                email TEXT NOT NULL,
                name TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'volunteer',
                status TEXT NOT NULL DEFAULT 'confirmed'
                    CHECK(status IN ('confirmed','waitlist')),
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS leads (
                email TEXT PRIMARY KEY,
                added_by TEXT NOT NULL,
                added_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS users (
                email TEXT PRIMARY KEY,
                account_type TEXT NOT NULL
                    CHECK(account_type IN ('volunteer','parent')),
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS parent_children (
                id INTEGER PRIMARY KEY,
                parent_email TEXT NOT NULL,
                child_email TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(parent_email, child_email)
            );
            CREATE TABLE IF NOT EXISTS waivers (
                id INTEGER PRIMARY KEY,
                email TEXT NOT NULL,
                signature TEXT NOT NULL,
                signed_date TEXT NOT NULL,
                signed_at TEXT NOT NULL,
                volunteer_signature TEXT NOT NULL DEFAULT '',
                guardian_signature TEXT NOT NULL DEFAULT '',
                phone TEXT NOT NULL DEFAULT '',
                media_consent TEXT NOT NULL DEFAULT '',
                esign_ack INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS email_queue (
                id INTEGER PRIMARY KEY,
                to_email TEXT NOT NULL,
                subject TEXT NOT NULL,
                text_body TEXT NOT NULL,
                html_body TEXT NOT NULL DEFAULT '',
                attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt_at TEXT NOT NULL,
                last_error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            """
        )
        for email in config.LEAD_EMAILS:
            conn.execute(
                "INSERT OR IGNORE INTO leads (email, added_by, added_at) VALUES (?, ?, ?)",
                (email, "env-seed", _now_iso()),
            )
        # Migrate databases created before the lead pool / time slots existed.
        event_cols = {r["name"] for r in conn.execute("PRAGMA table_info(events)")}
        if "lead_slots" not in event_cols:
            conn.execute(
                "ALTER TABLE events ADD COLUMN lead_slots INTEGER NOT NULL DEFAULT 1"
            )
        for column in ("start_time", "end_time"):
            if column not in event_cols:
                conn.execute(
                    f"ALTER TABLE events ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                )
        if "waitlist_slots" not in event_cols:
            conn.execute(
                "ALTER TABLE events ADD COLUMN waitlist_slots INTEGER NOT NULL DEFAULT 0"
            )
        if "reminder_sent_at" not in event_cols:
            conn.execute(
                "ALTER TABLE events ADD COLUMN reminder_sent_at TEXT NOT NULL DEFAULT ''"
            )
        for column in ("cancelled_at", "cancel_reason"):
            if column not in event_cols:
                conn.execute(
                    f"ALTER TABLE events ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                )
        if "published_at" not in event_cols:
            conn.execute(
                "ALTER TABLE events ADD COLUMN published_at TEXT NOT NULL DEFAULT ''"
            )
            # Backfill must stay INSIDE this guard: every event that predates
            # monthly releases was already visible to everyone. Run outside it,
            # this would publish live drafts on every boot.
            conn.execute("UPDATE events SET published_at = created_at")
        signup_cols = {r["name"] for r in conn.execute("PRAGMA table_info(signups)")}
        if "role" not in signup_cols:
            conn.execute(
                "ALTER TABLE signups ADD COLUMN role TEXT NOT NULL DEFAULT 'volunteer'"
            )
        if "status" not in signup_cols:
            conn.execute(
                "ALTER TABLE signups ADD COLUMN status TEXT NOT NULL DEFAULT 'confirmed'"
            )
        # Migrate waivers signed before the minors release (two signatures,
        # phone, media consent, e-signature acknowledgement) went in.
        waiver_cols = {r["name"] for r in conn.execute("PRAGMA table_info(waivers)")}
        for column in (
            "volunteer_signature",
            "guardian_signature",
            "phone",
            "media_consent",
        ):
            if column not in waiver_cols:
                conn.execute(
                    f"ALTER TABLE waivers ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                )
        if "esign_ack" not in waiver_cols:
            conn.execute(
                "ALTER TABLE waivers ADD COLUMN esign_ack INTEGER NOT NULL DEFAULT 0"
            )


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def get_lead_set() -> set[str]:
    with _connect() as conn:
        return {r["email"] for r in conn.execute("SELECT email FROM leads")}


def list_leads() -> list[str]:
    with _connect() as conn:
        return [r["email"] for r in conn.execute("SELECT email FROM leads ORDER BY email")]


def add_lead(email: str, added_by: str) -> bool:
    """Returns False if the email is already a lead."""
    with _connect() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO leads (email, added_by, added_at) VALUES (?, ?, ?)",
            (email.lower(), added_by, _now_iso()),
        )
        return cur.rowcount > 0


def remove_lead(email: str) -> bool:
    """Returns False if the email wasn't a lead."""
    with _connect() as conn:
        cur = conn.execute("DELETE FROM leads WHERE email = ?", (email.lower(),))
        return cur.rowcount > 0


def get_account_type(email: str) -> str | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT account_type FROM users WHERE email = ?", (email.lower(),)
        ).fetchone()
    return row["account_type"] if row else None


def set_account_type(email: str, account_type: str) -> None:
    with _connect() as conn:
        conn.execute(
            "INSERT INTO users (email, account_type, created_at) VALUES (?, ?, ?) "
            "ON CONFLICT(email) DO UPDATE SET account_type = excluded.account_type",
            (email.lower(), account_type, _now_iso()),
        )


def list_children(parent_email: str) -> list[str]:
    with _connect() as conn:
        return [
            r["child_email"]
            for r in conn.execute(
                "SELECT child_email FROM parent_children WHERE parent_email = ? "
                "ORDER BY created_at ASC",
                (parent_email.lower(),),
            )
        ]


def add_child(parent_email: str, child_email: str) -> bool:
    """Returns False if this child is already linked to this parent."""
    with _connect() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO parent_children "
            "(parent_email, child_email, created_at) VALUES (?, ?, ?)",
            (parent_email.lower(), child_email.lower(), _now_iso()),
        )
        return cur.rowcount > 0


def remove_child(parent_email: str, child_email: str) -> bool:
    with _connect() as conn:
        cur = conn.execute(
            "DELETE FROM parent_children WHERE parent_email = ? AND child_email = ?",
            (parent_email.lower(), child_email.lower()),
        )
        return cur.rowcount > 0


def upcoming_signups_for_email(email: str) -> list[dict]:
    today = datetime.now().strftime("%Y-%m-%d")
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT e.name, e.date, e.start_time, e.end_time, e.location,
                   s.role, s.status
            FROM signups s JOIN events e ON e.id = s.event_id
            WHERE s.email = ? AND e.date >= ?
            ORDER BY e.date ASC
            """,
            (email.lower(), today),
        ).fetchall()
    return [dict(r) for r in rows]


def event_start(event_date: str, start_time: str = "") -> datetime:
    """The event's start; midnight local time if no start time is set."""
    if start_time:
        try:
            return datetime.strptime(f"{event_date} {start_time}", "%Y-%m-%d %H:%M")
        except ValueError:
            pass
    return datetime.strptime(event_date, "%Y-%m-%d")


def can_cancel(event_date: str, start_time: str = "") -> bool:
    return event_start(event_date, start_time) - datetime.now() > CANCEL_CUTOFF


def in_promotion_window(event_date: str, start_time: str = "") -> bool:
    return event_start(event_date, start_time) - datetime.now() <= PROMOTION_WINDOW


def events_in_promotion_window() -> list[dict]:
    """Upcoming events close enough to the date for waitlist auto-promotion."""
    today = datetime.now().strftime("%Y-%m-%d")
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM events WHERE date >= ? AND cancelled_at = '' "
            "AND published_at != '' ORDER BY date ASC",
            (today,),
        ).fetchall()
    return [
        dict(r) for r in rows if in_promotion_window(r["date"], r["start_time"])
    ]


def events_needing_reminder() -> list[dict]:
    """Upcoming events within 48h of start whose reminder hasn't gone out."""
    now = datetime.now()
    today = now.strftime("%Y-%m-%d")
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM events WHERE date >= ? AND reminder_sent_at = '' "
            "AND cancelled_at = '' AND published_at != ''",
            (today,),
        ).fetchall()
    due = []
    for r in rows:
        start = event_start(r["date"], r["start_time"])
        if now < start and start - now <= REMINDER_LEAD:
            due.append(dict(r))
    return due


def confirmed_signups(event_id: int) -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT email, name FROM signups "
            "WHERE event_id = ? AND status = 'confirmed' ORDER BY created_at ASC",
            (event_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def event_signups(event_id: int) -> list[dict]:
    """Every signup for the event — confirmed and waitlisted, leads and
    volunteers — for notifying everyone (e.g. a cancellation)."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT email, name, role, status FROM signups "
            "WHERE event_id = ? ORDER BY created_at ASC",
            (event_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def mark_reminder_sent(event_id: int) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE events SET reminder_sent_at = ? WHERE id = ?",
            (_now_iso(), event_id),
        )


def save_waiver(
    email: str,
    volunteer_signature: str,
    guardian_signature: str,
    signed_date: str,
    phone: str,
    media_consent: str,
    esign_ack: bool,
) -> None:
    """Record one signing of the minors release. Append-only: re-signing next
    year adds a row, and waiver_valid() reads the most recent one."""
    with _connect() as conn:
        conn.execute(
            "INSERT INTO waivers (email, signature, signed_date, signed_at, "
            "volunteer_signature, guardian_signature, phone, media_consent, esign_ack) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                email.lower(),
                # Legacy column, kept in sync so anything reading it still works.
                volunteer_signature,
                signed_date,
                _now_iso(),
                volunteer_signature,
                guardian_signature,
                phone,
                media_consent,
                1 if esign_ack else 0,
            ),
        )


def waiver_valid(email: str) -> bool:
    """True if the most recent waiver signing is less than a year old."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT signed_at FROM waivers WHERE email = ? ORDER BY signed_at DESC LIMIT 1",
            (email.lower(),),
        ).fetchone()
    if row is None:
        return False
    try:
        signed = datetime.fromisoformat(row["signed_at"])
    except ValueError:
        return False
    return datetime.now() - signed < timedelta(days=365)


def auto_promote(event_id: int) -> list[dict]:
    """Fill open confirmed spots from the waitlist, in signup (queue) order.

    Skips entries whose role pool is full so a lead-role entry never blocks
    the volunteers behind it. Returns the promoted entries with the event
    fields needed for the notification email.
    """
    conn = _connect()
    promoted: list[dict] = []
    try:
        conn.execute("BEGIN IMMEDIATE")
        event = conn.execute(
            "SELECT * FROM events WHERE id = ?", (event_id,)
        ).fetchone()
        if event is None or event["cancelled_at"]:
            return []
        counts = dict(
            conn.execute(
                "SELECT role, COUNT(*) FROM signups "
                "WHERE event_id = ? AND status = 'confirmed' GROUP BY role",
                (event_id,),
            ).fetchall()
        )
        free = {
            "volunteer": event["total_slots"] - counts.get("volunteer", 0),
            "lead": event["lead_slots"] - counts.get("lead", 0),
        }
        waitlist = conn.execute(
            "SELECT id, email, name, role FROM signups "
            "WHERE event_id = ? AND status = 'waitlist' ORDER BY created_at ASC",
            (event_id,),
        ).fetchall()
        for row in waitlist:
            role = row["role"] if row["role"] in free else "volunteer"
            if free[role] <= 0:
                continue
            conn.execute(
                "UPDATE signups SET status = 'confirmed' WHERE id = ?", (row["id"],)
            )
            free[role] -= 1
            promoted.append(
                {
                    "email": row["email"],
                    "name": row["name"],
                    "role": row["role"],
                    "event_name": event["name"],
                    "date": event["date"],
                    "start_time": event["start_time"],
                    "end_time": event["end_time"],
                    "location": event["location"],
                }
            )
        conn.commit()
        return promoted
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def queue_email(
    to_email: str, subject: str, text_body: str, html_body: str, next_attempt_at: str
) -> None:
    with _connect() as conn:
        conn.execute(
            "INSERT INTO email_queue (to_email, subject, text_body, html_body, "
            "next_attempt_at, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (to_email, subject, text_body, html_body, next_attempt_at, _now_iso()),
        )


def due_queued_emails() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM email_queue WHERE next_attempt_at <= ? ORDER BY id ASC",
            (_now_iso(),),
        ).fetchall()
    return [dict(r) for r in rows]


def mark_email_sent(queue_id: int) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM email_queue WHERE id = ?", (queue_id,))


def mark_email_failed(
    queue_id: int, error: str, next_attempt_at: str, max_attempts: int = 7
) -> None:
    """Reschedules the email; gives up (deletes) once max_attempts is reached."""
    with _connect() as conn:
        conn.execute(
            "UPDATE email_queue SET attempts = attempts + 1, last_error = ?, "
            "next_attempt_at = ? WHERE id = ?",
            (error[:500], next_attempt_at, queue_id),
        )
        conn.execute(
            "DELETE FROM email_queue WHERE id = ? AND attempts >= ?",
            (queue_id, max_attempts),
        )


def _events_with_rosters(
    user_email: str, where_sql: str, params: tuple, order_sql: str
) -> list[dict]:
    """Load events matching where_sql, each with grouped rosters, per-pool
    counts, and this user's signup flags. Shared by list_upcoming/list_past."""
    user_email = user_email.lower()
    with _connect() as conn:
        events = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM events WHERE {where_sql} {order_sql}", params
            )
        ]
        if not events:
            return []
        placeholders = ",".join("?" * len(events))
        signups = conn.execute(
            f"""
            SELECT id, event_id, email, name, role, status FROM signups
            WHERE event_id IN ({placeholders})
            ORDER BY created_at ASC
            """,
            [e["id"] for e in events],
        ).fetchall()

    by_event: dict[int, dict] = {e["id"]: e for e in events}
    for e in events:
        e["leads"] = []
        e["volunteers"] = []
        e["waitlist"] = []
        e["user_signed_up"] = False
        e["user_waitlisted"] = False
        e["user_waitlist_position"] = 0
    for s in signups:
        event = by_event[s["event_id"]]
        entry = {"id": s["id"], "name": s["name"], "role": s["role"]}
        if s["status"] == "waitlist":
            event["waitlist"].append(entry)
            if s["email"] == user_email:
                event["user_waitlisted"] = True
                event["user_waitlist_position"] = len(event["waitlist"])
        else:
            (event["leads"] if s["role"] == "lead" else event["volunteers"]).append(entry)
            if s["email"] == user_email:
                event["user_signed_up"] = True
    return events


def list_upcoming(user_email: str) -> list[dict]:
    """Published upcoming events (today onward), with rosters and counts."""
    today = datetime.now().strftime("%Y-%m-%d")
    return _events_with_rosters(
        user_email,
        "date >= ? AND published_at != ''",
        (today,),
        "ORDER BY date ASC, name ASC",
    )


def list_past(user_email: str) -> list[dict]:
    """Published past events back to the retention cutoff, most recent first.

    Older events keep their rows — PAST_EVENT_RETENTION only trims the listing.
    """
    today = datetime.now().strftime("%Y-%m-%d")
    cutoff = (datetime.now() - PAST_EVENT_RETENTION).strftime("%Y-%m-%d")
    return _events_with_rosters(
        user_email,
        "date < ? AND date >= ? AND published_at != ''",
        (today, cutoff),
        "ORDER BY date DESC, name ASC",
    )


def list_drafts(user_email: str) -> list[dict]:
    """Unpublished events, oldest month first. Leads only — a draft is simply an
    event with no published_at, and a 'monthly release' is all the drafts
    sharing a YYYY-MM."""
    return _events_with_rosters(
        user_email, "published_at = ''", (), "ORDER BY date ASC, name ASC"
    )


def published_month_counts() -> list[dict]:
    """[{month, label, count}] for published upcoming events, so the release
    page can show what's already out."""
    today = datetime.now().strftime("%Y-%m-%d")
    with _connect() as conn:
        rows = conn.execute(
            "SELECT substr(date, 1, 7) AS month, COUNT(*) AS count FROM events "
            "WHERE date >= ? AND published_at != '' "
            "GROUP BY month ORDER BY month ASC",
            (today,),
        ).fetchall()
    return [
        {"month": r["month"], "label": month_label(r["month"]), "count": r["count"]}
        for r in rows
    ]


def publish_month(month: str) -> int:
    """Publish every draft dated in `month` (YYYY-MM). Returns how many went
    live. The published_at = '' predicate makes a double-submit a no-op."""
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE events SET published_at = ? "
            "WHERE substr(date, 1, 7) = ? AND published_at = ''",
            (_now_iso(), month),
        )
        return cur.rowcount


def get_event(event_id: int) -> dict | None:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    return dict(row) if row else None


def create_event(
    name: str,
    date: str,
    start_time: str,
    end_time: str,
    description: str,
    location: str,
    total_slots: int,
    lead_slots: int,
    waitlist_slots: int,
    created_by: str,
    published: bool = True,
) -> int:
    """Create an event. published=False makes it a draft: leads see it on the
    releases page, volunteers see nothing until the month is published."""
    now = _now_iso()
    with _connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO events (name, date, start_time, end_time, description,
                                location, total_slots, lead_slots, waitlist_slots,
                                published_at, created_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (name, date, start_time, end_time, description, location,
             total_slots, lead_slots, waitlist_slots,
             now if published else "", created_by, now),
        )
        return cur.lastrowid


def update_event(
    event_id: int,
    name: str,
    date: str,
    start_time: str,
    end_time: str,
    description: str,
    location: str,
    total_slots: int,
    lead_slots: int,
    waitlist_slots: int,
) -> bool:
    """Returns False if the event doesn't exist."""
    with _connect() as conn:
        counts = dict(
            conn.execute(
                "SELECT role, COUNT(*) FROM signups "
                "WHERE event_id = ? AND status = 'confirmed' GROUP BY role",
                (event_id,),
            ).fetchall()
        )
        waitlist_count = conn.execute(
            "SELECT COUNT(*) FROM signups WHERE event_id = ? AND status = 'waitlist'",
            (event_id,),
        ).fetchone()[0]
        if total_slots < counts.get("volunteer", 0):
            raise SlotsBelowSignupsError(
                f"Can't reduce volunteer spots below the "
                f"{counts['volunteer']} volunteers already signed up."
            )
        if lead_slots < counts.get("lead", 0):
            raise SlotsBelowSignupsError(
                f"Can't reduce lead spots below the "
                f"{counts['lead']} leads already signed up."
            )
        if waitlist_slots < waitlist_count:
            raise SlotsBelowSignupsError(
                f"Can't reduce waitlist spots below the "
                f"{waitlist_count} people already on the waitlist."
            )
        cur = conn.execute(
            """
            UPDATE events SET name = ?, date = ?, start_time = ?, end_time = ?,
                              description = ?, location = ?, total_slots = ?,
                              lead_slots = ?, waitlist_slots = ?
            WHERE id = ?
            """,
            (name, date, start_time, end_time, description, location,
             total_slots, lead_slots, waitlist_slots, event_id),
        )
        return cur.rowcount > 0


def delete_event(event_id: int) -> bool:
    """Removes the event and all of its signups. Returns False if not found."""
    with _connect() as conn:
        conn.execute("DELETE FROM signups WHERE event_id = ?", (event_id,))
        cur = conn.execute("DELETE FROM events WHERE id = ?", (event_id,))
        return cur.rowcount > 0


def cancel_event(event_id: int, reason: str) -> bool:
    """Mark an event cancelled, recording the lead's reason. Signups are kept
    so everyone can still be notified. Returns False if the event doesn't
    exist or was already cancelled."""
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE events SET cancelled_at = ?, cancel_reason = ? "
            "WHERE id = ? AND cancelled_at = ''",
            (_now_iso(), reason, event_id),
        )
        return cur.rowcount > 0


def month_label(iso_date: str) -> str:
    """'2026-03-14' -> 'March 2026' (falls back to the raw YYYY-MM)."""
    key = iso_date[:7]
    try:
        return datetime.strptime(key, "%Y-%m").strftime("%B %Y")
    except ValueError:
        return key


def _check_monthly_limit(
    conn: sqlite3.Connection, email: str, event_date: str, status: str
) -> None:
    """Volunteers get MAX_CONFIRMED_PER_MONTH events + MAX_WAITLIST_PER_MONTH
    waitlist spots per calendar month. Runs inside the caller's write lock so
    two simultaneous signups can't both slip past. Cancelled events don't count
    against anyone, and cancelling a signup deletes the row, so this self-heals.
    """
    count = conn.execute(
        """
        SELECT COUNT(*) FROM signups s JOIN events e ON e.id = s.event_id
        WHERE s.email = ? AND s.status = ? AND s.role != 'lead'
          AND substr(e.date, 1, 7) = ? AND e.cancelled_at = ''
        """,
        (email, status, event_date[:7]),
    ).fetchone()[0]
    limit = MAX_WAITLIST_PER_MONTH if status == "waitlist" else MAX_CONFIRMED_PER_MONTH
    if count < limit:
        return
    month = month_label(event_date)
    if status == "waitlist":
        raise MonthlyLimitError(
            f"You're already on a waitlist for {month}. Volunteers get 1 event "
            "plus 1 waitlist spot each month — leave that waitlist first if "
            "you'd rather have this one."
        )
    raise MonthlyLimitError(
        f"You're already signed up for an event in {month}. Volunteers get 1 event "
        "plus 1 waitlist spot each month — cancel that signup first if you'd "
        "rather take this one."
    )


def add_signup(
    event_id: int, email: str, name: str, role: str, status: str = "confirmed"
) -> None:
    email = email.lower()
    if status == "waitlist":
        pool_column = "waitlist_slots"
        full_message = "The waitlist for this event is full."
    elif role == "lead":
        pool_column = "lead_slots"
        full_message = "All lead spots for this event are taken."
    else:
        pool_column = "total_slots"
        full_message = "This event is full."
    conn = _connect()
    try:
        # BEGIN IMMEDIATE takes the write lock up front so two requests can't
        # both pass the slot check and oversell the last spot.
        conn.execute("BEGIN IMMEDIATE")
        event = conn.execute(
            f"SELECT {pool_column} AS pool_size, cancelled_at, published_at, date "
            "FROM events WHERE id = ?",
            (event_id,),
        ).fetchone()
        if event is None:
            raise EventsError("Event not found.")
        if not event["published_at"]:
            # Drafts are never linked anywhere, but event ids are sequential and
            # guessable, so the API has to say no too.
            raise EventsError("This event hasn't been published yet.")
        if event["cancelled_at"]:
            raise EventsError("This event has been cancelled.")
        already = conn.execute(
            "SELECT 1 FROM signups WHERE event_id = ? AND email = ?", (event_id, email)
        ).fetchone()
        if already:
            raise AlreadySignedUpError("You're already signed up for this event.")
        if role != "lead":
            _check_monthly_limit(conn, email, event["date"], status)
        if status == "waitlist":
            count = conn.execute(
                "SELECT COUNT(*) FROM signups WHERE event_id = ? AND status = 'waitlist'",
                (event_id,),
            ).fetchone()[0]
        else:
            count = conn.execute(
                "SELECT COUNT(*) FROM signups "
                "WHERE event_id = ? AND role = ? AND status = 'confirmed'",
                (event_id, role),
            ).fetchone()[0]
        if count >= event["pool_size"]:
            raise EventFullError(full_message)
        conn.execute(
            "INSERT INTO signups (event_id, email, name, role, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (event_id, email, name, role, status, _now_iso()),
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_own_signup(event_id: int, email: str) -> dict | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT id, role, status FROM signups WHERE event_id = ? AND email = ?",
            (event_id, email.lower()),
        ).fetchone()
    return dict(row) if row else None


def promote_signup(event_id: int, signup_id: int) -> dict:
    """Move a waitlisted signup into its role's confirmed pool (lead action).

    Returns the promoted person's {email, name} for the notification email.
    """
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT email, name, role, status FROM signups WHERE id = ? AND event_id = ?",
            (signup_id, event_id),
        ).fetchone()
        if row is None:
            raise EventsError("Signup not found for this event.")
        if row["status"] != "waitlist":
            raise EventsError("That person already has a confirmed spot.")
        cancelled = conn.execute(
            "SELECT cancelled_at FROM events WHERE id = ?", (event_id,)
        ).fetchone()
        if cancelled is None or cancelled["cancelled_at"]:
            raise EventsError("This event has been cancelled.")
        pool_column = "lead_slots" if row["role"] == "lead" else "total_slots"
        pool_size = conn.execute(
            f"SELECT {pool_column} FROM events WHERE id = ?", (event_id,)
        ).fetchone()[0]
        count = conn.execute(
            "SELECT COUNT(*) FROM signups "
            "WHERE event_id = ? AND role = ? AND status = 'confirmed'",
            (event_id, row["role"]),
        ).fetchone()[0]
        if count >= pool_size:
            raise EventFullError("No open spot to promote into — free one up first.")
        conn.execute(
            "UPDATE signups SET status = 'confirmed' WHERE id = ?", (signup_id,)
        )
        conn.commit()
        return {"email": row["email"], "name": row["name"]}
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def cancel_own_signup(event_id: int, email: str) -> bool:
    """Returns False if the user had no signup for this event."""
    with _connect() as conn:
        cur = conn.execute(
            "DELETE FROM signups WHERE event_id = ? AND email = ?",
            (event_id, email.lower()),
        )
        return cur.rowcount > 0


def remove_signup(event_id: int, signup_id: int) -> dict | None:
    """Lead-only removal. Returns the removed row's {status, role}, or None."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT status, role FROM signups WHERE id = ? AND event_id = ?",
            (signup_id, event_id),
        ).fetchone()
        if row is None:
            return None
        conn.execute("DELETE FROM signups WHERE id = ?", (signup_id,))
        return dict(row)
