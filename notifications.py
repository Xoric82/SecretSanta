"""
Email notifications for the Secret Santa app.

Flow:
  1. A change happens (item added / item marked purchased). record_*() fans it out into
     notification_events, one row per subscriber who has consented and has an email address.
     The list owner and the person who made the change are never recipients.
  2. process_due() batches each recipient's events into a single digest email once their
     events have been quiet for NOTIFY_DELAY_MINUTES (or have waited NOTIFY_MAX_WAIT_MINUTES).
     Un-marking a purchase inside that window cancels its notification, so "oops" clicks
     never go out.
  3. Digests are written to the email_outbox table; send_pending() delivers them over SMTP
     with retries. A background worker thread runs steps 2 and 3.

Configuration (environment or .env):
  SMTP_HOST, SMTP_PORT (465 = implicit TLS, 587 = STARTTLS), SMTP_SECURITY (ssl|starttls),
  SMTP_USERNAME, SMTP_PASSWORD, SMTP_FROM, SITE_URL,
  NOTIFY_DELAY_MINUTES (default 5), NOTIFY_MAX_WAIT_MINUTES (default 30)
"""

import html
import os
import secrets
import smtplib
import ssl
import threading
import time
from collections import deque
from datetime import datetime, timezone, timedelta
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid, parseaddr
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

import database as db

MAX_SEND_ATTEMPTS = 6
SENT_RETENTION_DAYS = 7  # sent emails mention purchases; don't keep them around
TEST_EMAIL_COOLDOWN_SECONDS = 60
SHARE_EMAIL_LIMIT = 10            # wishlist emails a user can send...
SHARE_EMAIL_WINDOW_SECONDS = 3600  # ...per rolling hour
SHARE_NOTE_MAX_LENGTH = 1000

_observed_site_url = ""
_wake = threading.Event()
_test_email_last_sent: Dict[int, float] = {}
_test_email_lock = threading.Lock()
_share_email_sends: Dict[int, deque] = {}


# ==========================================
# Configuration
# ==========================================

def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def smtp_settings() -> Dict[str, Any]:
    host = _env("SMTP_HOST")
    port = int(_env("SMTP_PORT", "465") or 465)
    security = _env("SMTP_SECURITY").lower() or ("ssl" if port == 465 else "starttls")
    username = _env("SMTP_USERNAME")
    from_addr = _env("SMTP_FROM") or (formataddr(("Secret Santa", username)) if username else "")
    return {
        "host": host,
        "port": port,
        "security": security,
        "username": username,
        "password": os.environ.get("SMTP_PASSWORD", ""),
        "from": from_addr,
    }


def is_enabled() -> bool:
    cfg = smtp_settings()
    return bool(cfg["host"] and cfg["from"])


def delay_minutes() -> float:
    try:
        return max(0.0, float(_env("NOTIFY_DELAY_MINUTES", "5")))
    except ValueError:
        return 5.0


def max_wait_minutes() -> float:
    try:
        return max(delay_minutes(), float(_env("NOTIFY_MAX_WAIT_MINUTES", "30")))
    except ValueError:
        return 30.0


def observe_site_url(url: str):
    """Remembers the public URL seen on incoming requests, used when SITE_URL isn't set."""
    global _observed_site_url
    if url and not _observed_site_url:
        _observed_site_url = url


def site_url() -> str:
    return (_env("SITE_URL") or _observed_site_url).rstrip("/")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def wake_worker():
    _wake.set()


# ==========================================
# Account notification settings
# ==========================================

def get_settings(user_id: int, db_path: Optional[str] = None) -> Dict[str, Any]:
    conn = db.get_db_connection(db_path)
    try:
        row = conn.execute(
            "SELECT email, notify_consent, notify_consent_at FROM users WHERE id = ? AND parent_id IS NULL",
            (user_id,)
        ).fetchone()
    finally:
        conn.close()
    if not row:
        raise LookupError("User not found")
    return {
        "email": row["email"] or "",
        "notify_consent": bool(row["notify_consent"]),
        "notify_consent_at": row["notify_consent_at"],
        "email_enabled": is_enabled(),
    }


def update_settings(user_id: int, email: str, notify_consent: bool, db_path: Optional[str] = None) -> Dict[str, Any]:
    clean_email = db.normalize_email(email)
    if notify_consent and not clean_email:
        raise ValueError("Add an email address to receive notifications")

    conn = db.get_db_connection(db_path)
    try:
        with conn:
            row = conn.execute(
                "SELECT notify_consent, email_token FROM users WHERE id = ? AND parent_id IS NULL", (user_id,)
            ).fetchone()
            if not row:
                raise LookupError("User not found")
            turning_on = notify_consent and not row["notify_consent"]
            conn.execute(
                """
                UPDATE users
                SET email = ?, notify_consent = ?,
                    notify_consent_at = CASE WHEN ? THEN ? WHEN ? THEN NULL ELSE notify_consent_at END,
                    email_token = COALESCE(email_token, ?)
                WHERE id = ?
                """,
                (clean_email or None, 1 if notify_consent else 0,
                 1 if turning_on else 0, _now().isoformat(), 0 if notify_consent else 1,
                 secrets.token_urlsafe(24), user_id)
            )
            if not notify_consent:
                # Nothing pending should go out after consent is withdrawn
                conn.execute("DELETE FROM notification_events WHERE recipient_id = ?", (user_id,))
    finally:
        conn.close()

    if turning_on:
        auto_subscribe_user(user_id, db_path=db_path)
    return get_settings(user_id, db_path=db_path)


def unsubscribe_by_token(token: str, db_path: Optional[str] = None) -> Optional[str]:
    """One-click unsubscribe from an email link. Returns the user's display name, or None."""
    if not token or len(token) > 100:
        return None
    conn = db.get_db_connection(db_path)
    try:
        with conn:
            row = conn.execute(
                "SELECT id, display_name FROM users WHERE email_token = ? AND parent_id IS NULL", (token,)
            ).fetchone()
            if not row:
                return None
            conn.execute("UPDATE users SET notify_consent = 0, notify_consent_at = NULL WHERE id = ?", (row["id"],))
            conn.execute("DELETE FROM notification_events WHERE recipient_id = ?", (row["id"],))
            return row["display_name"]
    finally:
        conn.close()


# ==========================================
# Subscriptions ("following" a wishlist)
# ==========================================

def follow(subscriber_id: int, target_user_id: int, db_path: Optional[str] = None):
    if subscriber_id == target_user_id:
        raise ValueError("You can't follow your own wishlist")
    conn = db.get_db_connection(db_path)
    try:
        with conn:
            target = conn.execute("SELECT id FROM users WHERE id = ?", (target_user_id,)).fetchone()
            if not target:
                raise LookupError("User not found")
            conn.execute(
                """
                INSERT INTO subscriptions (subscriber_id, target_user_id, source, created_at)
                VALUES (?, ?, 'manual', ?)
                ON CONFLICT(subscriber_id, target_user_id) DO UPDATE SET source = 'manual'
                """,
                (subscriber_id, target_user_id, _now().isoformat())
            )
    finally:
        conn.close()


def unfollow(subscriber_id: int, target_user_id: int, db_path: Optional[str] = None) -> bool:
    conn = db.get_db_connection(db_path)
    try:
        with conn:
            cur = conn.execute(
                "DELETE FROM subscriptions WHERE subscriber_id = ? AND target_user_id = ?",
                (subscriber_id, target_user_id)
            )
            conn.execute(
                "DELETE FROM notification_events WHERE recipient_id = ? AND target_user_id = ?",
                (subscriber_id, target_user_id)
            )
            return cur.rowcount > 0
    finally:
        conn.close()


def list_following(subscriber_id: int, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    conn = db.get_db_connection(db_path)
    try:
        rows = conn.execute(
            """
            SELECT s.target_user_id, s.source, u.display_name, u.parent_id,
                   p.display_name AS parent_display_name
            FROM subscriptions s
            JOIN users u ON u.id = s.target_user_id
            LEFT JOIN users p ON p.id = u.parent_id
            WHERE s.subscriber_id = ?
            ORDER BY u.display_name
            """,
            (subscriber_id,)
        ).fetchall()
    finally:
        conn.close()
    return [{
        "target_user_id": r["target_user_id"],
        "display_name": r["display_name"],
        "is_child": r["parent_id"] is not None,
        "parent_display_name": r["parent_display_name"],
        "source": r["source"],
    } for r in rows]


def _auto_subscribe_rows(conn, where_sql: str, params: tuple):
    """
    Draw-based follows: each consenting adult follows their own recipient's list, and a parent
    follows the lists of their children's recipients (they shop on the children's behalf).
    INSERT OR IGNORE keeps any existing manual follow as 'manual'.
    """
    now = _now().isoformat()
    conn.execute(
        f"""
        INSERT OR IGNORE INTO subscriptions (subscriber_id, target_user_id, source, created_at)
        SELECT COALESCE(g.parent_id, g.id) AS subscriber_id, a.receiver_id, 'draw', ?
        FROM assignments a
        JOIN users g ON g.id = a.giver_id
        JOIN users sub ON sub.id = COALESCE(g.parent_id, g.id)
        WHERE sub.notify_consent = 1
          AND COALESCE(g.parent_id, g.id) != a.receiver_id
          {where_sql}
        """,
        (now, *params)
    )


def auto_subscribe_for_draw(db_path: Optional[str] = None):
    conn = db.get_db_connection(db_path)
    try:
        with conn:
            _auto_subscribe_rows(conn, "", ())
    finally:
        conn.close()


def auto_subscribe_user(user_id: int, db_path: Optional[str] = None):
    conn = db.get_db_connection(db_path)
    try:
        with conn:
            _auto_subscribe_rows(conn, "AND COALESCE(g.parent_id, g.id) = ?", (user_id,))
    finally:
        conn.close()


def remove_draw_subscriptions(db_path: Optional[str] = None):
    conn = db.get_db_connection(db_path)
    try:
        with conn:
            conn.execute("DELETE FROM subscriptions WHERE source = 'draw'")
    finally:
        conn.close()


# ==========================================
# Recording changes
# ==========================================

def _record(kind: str, item_id: int, actor_id: int, db_path: Optional[str] = None) -> int:
    if not is_enabled():
        return 0
    conn = db.get_db_connection(db_path)
    try:
        with conn:
            item = conn.execute("SELECT user_id FROM wishlist_items WHERE id = ?", (item_id,)).fetchone()
            if not item:
                return 0
            target = item["user_id"]
            cur = conn.execute(
                """
                INSERT INTO notification_events (recipient_id, kind, target_user_id, item_id, actor_id, created_at)
                SELECT s.subscriber_id, ?, ?, ?, ?, ?
                FROM subscriptions s
                JOIN users u ON u.id = s.subscriber_id
                WHERE s.target_user_id = ?
                  AND s.subscriber_id != ?          -- never the list owner
                  AND s.subscriber_id != ?          -- never the person who made the change
                  AND u.notify_consent = 1
                  AND COALESCE(u.email, '') != ''
                """,
                (kind, target, item_id, actor_id, _now().isoformat(), target, target, actor_id)
            )
            return cur.rowcount
    finally:
        conn.close()


def record_item_added(item_id: int, actor_id: int, db_path: Optional[str] = None) -> int:
    return _record("item_added", item_id, actor_id, db_path=db_path)


def record_item_purchased(item_id: int, buyer_id: int, db_path: Optional[str] = None) -> int:
    return _record("item_purchased", item_id, buyer_id, db_path=db_path)


def cancel_item_purchased(item_id: int, db_path: Optional[str] = None) -> int:
    """Called when a purchase is un-marked: drops notifications that haven't gone out yet."""
    conn = db.get_db_connection(db_path)
    try:
        with conn:
            return conn.execute(
                "DELETE FROM notification_events WHERE item_id = ? AND kind = 'item_purchased'", (item_id,)
            ).rowcount
    finally:
        conn.close()


# ==========================================
# Digest batching
# ==========================================

def process_due(now: Optional[datetime] = None, db_path: Optional[str] = None) -> int:
    """Turns each recipient's settled events into one digest email in the outbox. Returns emails queued."""
    now = now or _now()
    quiet_cutoff = (now - timedelta(minutes=delay_minutes())).isoformat()
    max_wait_cutoff = (now - timedelta(minutes=max_wait_minutes())).isoformat()
    queued = 0

    conn = db.get_db_connection(db_path)
    try:
        due = conn.execute(
            """
            SELECT recipient_id FROM notification_events
            GROUP BY recipient_id
            HAVING MAX(created_at) <= ? OR MIN(created_at) <= ?
            """,
            (quiet_cutoff, max_wait_cutoff)
        ).fetchall()
        event_settings = db.get_event_settings(db_path=db_path)

        for due_row in due:
            recipient_id = due_row["recipient_id"]
            with conn:
                recipient = conn.execute(
                    """
                    SELECT id, display_name, email, notify_consent, email_token
                    FROM users WHERE id = ? AND parent_id IS NULL
                    """,
                    (recipient_id,)
                ).fetchone()
                events = conn.execute(
                    """
                    SELECT e.id, e.kind, e.target_user_id, e.item_id, e.actor_id, e.created_at,
                           i.title, i.price, i.url, i.description, i.priority,
                           o.display_name AS owner_name, o.parent_id AS owner_parent_id,
                           op.display_name AS owner_parent_name,
                           p.buyer_id AS current_buyer_id,
                           b.display_name AS buyer_name,
                           a.display_name AS actor_name
                    FROM notification_events e
                    JOIN wishlist_items i ON i.id = e.item_id
                    JOIN users o ON o.id = e.target_user_id
                    LEFT JOIN users op ON op.id = o.parent_id
                    LEFT JOIN purchases p ON p.item_id = e.item_id
                    LEFT JOIN users b ON b.id = p.buyer_id
                    LEFT JOIN users a ON a.id = e.actor_id
                    WHERE e.recipient_id = ?
                    ORDER BY e.created_at, e.id
                    """,
                    (recipient_id,)
                ).fetchall()
                conn.execute("DELETE FROM notification_events WHERE recipient_id = ?", (recipient_id,))

                if not recipient or not recipient["notify_consent"] or not recipient["email"]:
                    continue

                groups = _group_events(recipient_id, events)
                if not groups:
                    continue

                token = recipient["email_token"]
                if not token:
                    token = secrets.token_urlsafe(24)
                    conn.execute("UPDATE users SET email_token = ? WHERE id = ?", (token, recipient_id))
                unsubscribe_url = _unsubscribe_url(token)
                subject, text_body, html_body = render_digest(
                    recipient["display_name"], groups, event_settings, site_url(), unsubscribe_url
                )
                _enqueue(conn, recipient_id, recipient["email"], subject, text_body, html_body, unsubscribe_url)
                queued += 1
    finally:
        conn.close()
    return queued


def _group_events(recipient_id: int, events) -> List[Dict[str, Any]]:
    groups: Dict[int, Dict[str, Any]] = {}
    seen = set()
    for e in events:
        # Defence in depth: never tell anyone about their own list
        if e["target_user_id"] == recipient_id:
            continue
        key = (e["kind"], e["item_id"])
        if key in seen:
            continue
        seen.add(key)
        if e["kind"] == "item_purchased":
            # Skip if the purchase was undone (or the item re-bought by the recipient themselves)
            if e["current_buyer_id"] is None or e["current_buyer_id"] == recipient_id:
                continue
        group = groups.setdefault(e["target_user_id"], {
            "owner_id": e["target_user_id"],
            "owner_name": e["owner_name"],
            "is_child": e["owner_parent_id"] is not None,
            "parent_name": e["owner_parent_name"],
            "added": [],
            "purchased": [],
        })
        item = {
            "item_id": e["item_id"],
            "title": e["title"],
            "price": e["price"] or "",
            "url": e["url"] or "",
            "description": e["description"] or "",
            "priority": e["priority"],
        }
        if e["kind"] == "item_added":
            item["added_by"] = e["actor_name"] if e["actor_id"] != e["target_user_id"] else None
            group["added"].append(item)
        else:
            item["buyer_name"] = e["buyer_name"] or "someone"
            group["purchased"].append(item)
    # An item that was added AND bought within the same digest is shown once, under "bought"
    for g in groups.values():
        bought_ids = {i["item_id"] for i in g["purchased"]}
        for item in g["purchased"]:
            item["was_new"] = any(a["item_id"] == item["item_id"] for a in g["added"])
        g["added"] = [a for a in g["added"] if a["item_id"] not in bought_ids]
    return [g for g in groups.values() if g["added"] or g["purchased"]]


def _unsubscribe_url(token: str) -> str:
    base = site_url()
    return f"{base}/api/email/unsubscribe?token={quote(token)}" if base else ""


def _enqueue(conn, recipient_id: Optional[int], to_address: str, subject: str,
             text_body: str, html_body: str, unsubscribe_url: str = "", reply_to: str = ""):
    now = _now().isoformat()
    conn.execute(
        """
        INSERT INTO email_outbox (recipient_id, to_address, subject, text_body, html_body,
                                  unsubscribe_url, reply_to, status, attempts, next_attempt_at, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?)
        """,
        (recipient_id, to_address, subject, text_body, html_body, unsubscribe_url or None,
         reply_to or None, now, now)
    )


def queue_test_email(user_id: int, db_path: Optional[str] = None) -> str:
    """Queues a test email to the user's saved address. Returns the address."""
    if not is_enabled():
        raise ValueError("Email isn't set up on this server yet. Ask the organiser to configure SMTP.")
    with _test_email_lock:
        last = _test_email_last_sent.get(user_id, 0)
        if time.monotonic() - last < TEST_EMAIL_COOLDOWN_SECONDS:
            raise ValueError("A test email was just sent. Please wait a minute before sending another.")
        _test_email_last_sent[user_id] = time.monotonic()

    conn = db.get_db_connection(db_path)
    try:
        with conn:
            row = conn.execute(
                "SELECT display_name, email, email_token FROM users WHERE id = ? AND parent_id IS NULL", (user_id,)
            ).fetchone()
            if not row or not row["email"]:
                raise ValueError("Save an email address first")
            token = row["email_token"]
            if not token:
                token = secrets.token_urlsafe(24)
                conn.execute("UPDATE users SET email_token = ? WHERE id = ?", (token, user_id))
            unsubscribe_url = _unsubscribe_url(token)
            subject, text_body, html_body = render_test_email(
                row["display_name"], db.get_event_settings(db_path=db_path), site_url(), unsubscribe_url
            )
            _enqueue(conn, user_id, row["email"], subject, text_body, html_body, unsubscribe_url)
    finally:
        conn.close()
    wake_worker()
    return row["email"]


def send_wishlist_email(sender_id: int, owner_id: int, to_address: str, note: str = "",
                        db_path: Optional[str] = None) -> str:
    """
    Emails a wishlist to anyone (e.g. a grandparent outside the app). The caller must already have
    checked that sender_id may manage owner_id's list. Purchase status is never included.
    Returns the normalised recipient address.
    """
    if not is_enabled():
        raise ValueError("Email isn't set up on this server yet. Ask the organiser to configure SMTP.")
    to_address = db.normalize_email(to_address)
    if not to_address:
        raise ValueError("Enter the email address to send the wishlist to")
    note = (note or "").strip()
    if len(note) > SHARE_NOTE_MAX_LENGTH:
        raise ValueError(f"Keep your message under {SHARE_NOTE_MAX_LENGTH} characters")

    sender = db.get_user(sender_id, db_path)
    data = db.get_wishlist_share_data(owner_id, db_path)
    if not sender or not data:
        raise ValueError("Wishlist not found")
    if not data["items"]:
        raise ValueError("Add some gift ideas before sending this wishlist")

    with _test_email_lock:
        now = time.monotonic()
        sends = _share_email_sends.setdefault(sender_id, deque())
        while sends and now - sends[0] > SHARE_EMAIL_WINDOW_SECONDS:
            sends.popleft()
        if len(sends) >= SHARE_EMAIL_LIMIT:
            raise ValueError("You've sent a lot of wishlists in the last hour. Please try again later.")
        sends.append(now)

    conn = db.get_db_connection(db_path)
    try:
        with conn:
            row = conn.execute("SELECT email FROM users WHERE id = ?", (sender_id,)).fetchone()
            sender_email = (row["email"] if row else "") or ""
            reply_to = formataddr((sender["display_name"], sender_email)) if sender_email else ""
            subject, text_body, html_body = render_shared_wishlist(
                sender["display_name"], data["name"], owner_id == sender_id,
                data["items"], data["event"], note, bool(sender_email)
            )
            _enqueue(conn, None, to_address, subject, text_body, html_body, reply_to=reply_to)
    finally:
        conn.close()
    wake_worker()
    return to_address


# ==========================================
# Sending (SMTP outbox)
# ==========================================

def build_message(row, cfg: Dict[str, Any]) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = cfg["from"]
    msg["To"] = row["to_address"]
    msg["Subject"] = row["subject"]
    msg["Date"] = formatdate(localtime=False)
    domain = parseaddr(cfg["from"])[1].rpartition("@")[2] or None
    msg["Message-ID"] = make_msgid(domain=domain)
    msg["Auto-Submitted"] = "auto-generated"
    if "reply_to" in row.keys() and row["reply_to"]:
        msg["Reply-To"] = row["reply_to"]
    if row["unsubscribe_url"]:
        msg["List-Unsubscribe"] = f"<{row['unsubscribe_url']}>"
        msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    msg.set_content(row["text_body"])
    msg.add_alternative(row["html_body"], subtype="html")
    return msg


def smtp_send(msg: EmailMessage, cfg: Optional[Dict[str, Any]] = None):
    cfg = cfg or smtp_settings()
    context = ssl.create_default_context()
    if cfg["security"] == "ssl":
        server = smtplib.SMTP_SSL(cfg["host"], cfg["port"], context=context, timeout=30)
    else:
        server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=30)
    try:
        if cfg["security"] == "starttls":
            server.starttls(context=context)
        if cfg["username"]:
            server.login(cfg["username"], cfg["password"])
        server.send_message(msg)
    finally:
        try:
            server.quit()
        except Exception:
            pass


def send_pending(sender: Optional[Callable[[EmailMessage], None]] = None, now: Optional[datetime] = None,
                 limit: int = 25, db_path: Optional[str] = None) -> Tuple[int, int]:
    """Delivers due outbox emails. Returns (sent, failed_this_round)."""
    if sender is None:
        if not is_enabled():
            return (0, 0)
        cfg = smtp_settings()
        sender = lambda m: smtp_send(m, cfg)  # noqa: E731
    else:
        cfg = smtp_settings()
        if not cfg["from"]:
            cfg["from"] = "Secret Santa <santa@localhost>"

    now = now or _now()
    conn = db.get_db_connection(db_path)
    sent = failed = 0
    try:
        rows = conn.execute(
            """
            SELECT * FROM email_outbox
            WHERE status = 'pending' AND next_attempt_at <= ?
            ORDER BY id LIMIT ?
            """,
            (now.isoformat(), limit)
        ).fetchall()
        for row in rows:
            try:
                sender(build_message(row, cfg))
                with conn:
                    conn.execute(
                        "UPDATE email_outbox SET status = 'sent', sent_at = ?, attempts = attempts + 1, last_error = NULL WHERE id = ?",
                        (_now().isoformat(), row["id"])
                    )
                sent += 1
            except Exception as e:  # network, auth, refused recipient...
                attempts = row["attempts"] + 1
                give_up = attempts >= MAX_SEND_ATTEMPTS
                retry_at = now + timedelta(minutes=2 ** attempts)  # 2, 4, 8, 16, 32 minutes
                with conn:
                    conn.execute(
                        "UPDATE email_outbox SET attempts = ?, status = ?, next_attempt_at = ?, last_error = ? WHERE id = ?",
                        (attempts, "failed" if give_up else "pending", retry_at.isoformat(), str(e)[:500], row["id"])
                    )
                failed += 1
                print(f"[email] send to outbox #{row['id']} failed (attempt {attempts}): {e}")

        with conn:
            conn.execute(
                "DELETE FROM email_outbox WHERE status = 'sent' AND sent_at <= ?",
                ((now - timedelta(days=SENT_RETENTION_DAYS)).isoformat(),)
            )
    finally:
        conn.close()
    return (sent, failed)


def get_outbox_status(db_path: Optional[str] = None) -> Dict[str, Any]:
    conn = db.get_db_connection(db_path)
    try:
        counts = {r["status"]: r["n"] for r in conn.execute(
            "SELECT status, COUNT(*) AS n FROM email_outbox GROUP BY status"
        )}
        last_error = conn.execute(
            "SELECT last_error FROM email_outbox WHERE last_error IS NOT NULL ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    return {
        "pending": counts.get("pending", 0),
        "sent": counts.get("sent", 0),
        "failed": counts.get("failed", 0),
        "last_error": last_error["last_error"] if last_error else None,
    }


def _worker_loop(stop: threading.Event, interval: float):
    while not stop.is_set():
        try:
            process_due()
            send_pending()
        except Exception as e:
            print(f"[email] worker error: {e}")
        _wake.wait(interval)
        _wake.clear()


def start_worker(interval: float = 30.0) -> Optional[threading.Event]:
    """Starts the background digest/sender thread. Returns a stop Event, or None if email is off."""
    if not is_enabled():
        print("Email notifications disabled (SMTP_HOST / SMTP_FROM not set)")
        return None
    stop = threading.Event()
    threading.Thread(target=_worker_loop, args=(stop, interval), name="email-worker", daemon=True).start()
    cfg = smtp_settings()
    print(f"Email notifications enabled via {cfg['host']}:{cfg['port']} ({cfg['security']})")
    return stop


# ==========================================
# Email templates (festive HTML + plain-text alternative)
# ==========================================

# Email-safe palette: solid colours, inline styles, table layout (works in Gmail/Outlook/Apple Mail)
RED = "#b3001b"
DARK_RED = "#7a0012"
GREEN = "#1b4332"
LIGHT_GREEN = "#e8f5e9"
GOLD = "#e9b949"
CREAM = "#fbf7ef"
INK = "#1f2933"
MUTED = "#5f6b7a"
FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif"


def _e(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


def _safe_link(url: str) -> str:
    url = (url or "").strip()
    return url if url.lower().startswith(("https://", "http://")) else ""


def _possessive(name: str) -> str:
    return f"{name}'s"


def _button(label: str, href: str) -> str:
    return f"""
      <table role="presentation" cellspacing="0" cellpadding="0" border="0" style="margin: 8px 0 4px;">
        <tr><td bgcolor="{RED}" style="border-radius: 999px;">
          <a href="{_e(href)}" style="display: inline-block; padding: 11px 22px; font-family: {FONT};
             font-size: 15px; font-weight: 700; color: #ffffff; text-decoration: none; border-radius: 999px;">
            {_e(label)}
          </a>
        </td></tr>
      </table>"""


def _layout(preheader: str, heading: str, body_html: str, event: Dict[str, Any],
            site: str, unsubscribe_url: str, footer_reason: str, footer_html: Optional[str] = None) -> str:
    event_name = _e(event.get("event_name") or "Family Secret Santa")
    meta_bits = []
    if (event.get("budget_limit") or "").strip():
        meta_bits.append(f"💰 Budget: {_e(event['budget_limit'])}")
    if (event.get("reveal_date") or "").strip():
        meta_bits.append(f"📅 {_e(event['reveal_date'])}")
    meta = " &nbsp;·&nbsp; ".join(meta_bits)
    manage = f'<a href="{_e(site)}/#account" style="color: {GREEN}; font-weight: 600;">My Account</a>' if site else "My Account"
    unsub = (f' &nbsp;·&nbsp; <a href="{_e(unsubscribe_url)}" style="color: {MUTED};">Unsubscribe from all emails</a>'
             if unsubscribe_url else "")
    if footer_html is None:
        footer_html = f"{_e(footer_reason)}<br>\n        Change what you get in {manage}{unsub}"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light">
<meta name="supported-color-schemes" content="light">
<title>{_e(heading)}</title>
</head>
<body style="margin: 0; padding: 0; background-color: {GREEN};">
<div style="display: none; max-height: 0; overflow: hidden; opacity: 0;">{_e(preheader)}&nbsp;&zwnj;&nbsp;&zwnj;&nbsp;&zwnj;</div>
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" bgcolor="{GREEN}" style="background-color: {GREEN};">
  <tr><td align="center" style="padding: 24px 12px;">

    <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="max-width: 600px;">
      <!-- snowfall -->
      <tr><td align="center" style="font-size: 16px; line-height: 18px; color: #ffffff; letter-spacing: 8px; padding-bottom: 12px; white-space: nowrap;">
        ❄ ✦ ❅ ✦ ❄ ✦ ❆
      </td></tr>

      <!-- header -->
      <tr><td bgcolor="{RED}" style="background-color: {RED}; border-radius: 16px 16px 0 0; padding: 28px 28px 22px; text-align: center; border-bottom: 6px solid {GOLD};">
        <div style="font-size: 40px; line-height: 44px;">🎄🎁🎄</div>
        <div style="font-family: Georgia, 'Times New Roman', serif; font-size: 28px; line-height: 34px; font-weight: 700; color: #ffffff; margin-top: 8px;">
          {event_name}
        </div>
        {f'<div style="font-family: {FONT}; font-size: 14px; color: #ffe3e6; margin-top: 6px;">{meta}</div>' if meta else ''}
      </td></tr>

      <!-- body -->
      <tr><td bgcolor="{CREAM}" style="background-color: {CREAM}; padding: 28px; font-family: {FONT}; color: {INK}; font-size: 16px; line-height: 24px;">
        <h1 style="margin: 0 0 16px; font-family: Georgia, 'Times New Roman', serif; font-size: 22px; line-height: 28px; color: {DARK_RED};">
          {_e(heading)}
        </h1>
        {body_html}
      </td></tr>

      <!-- footer -->
      <tr><td bgcolor="#ffffff" style="background-color: #ffffff; border-radius: 0 0 16px 16px; padding: 18px 28px; font-family: {FONT}; font-size: 12px; line-height: 18px; color: {MUTED}; text-align: center; border-top: 1px dashed #e2d7c3;">
        {footer_html}
      </td></tr>

      <tr><td align="center" style="font-family: {FONT}; font-size: 13px; color: #cfe8d6; padding-top: 14px;">
        🦌 Ho ho ho! Sent with love from the Secret Santa elves 🦌
      </td></tr>
    </table>

  </td></tr>
</table>
</body>
</html>"""


def _item_html(item: Dict[str, Any], status_line: str, accent: str) -> str:
    title = _e(item["title"])
    link = _safe_link(item.get("url", ""))
    if link:
        title = f'<a href="{_e(link)}" style="color: {INK}; text-decoration: underline;">{title}</a>'
    price = f' <span style="color: {GREEN}; font-weight: 700;">· {_e(item["price"])}</span>' if item.get("price") else ""
    star = "⭐ " if item.get("priority") == 2 else ""
    desc = ""
    if item.get("description"):
        desc = (f'<div style="font-size: 14px; line-height: 20px; color: {MUTED}; margin-top: 4px;">'
                + "<br>".join(_e(line) for line in item["description"].strip().splitlines() if line.strip())
                + "</div>")
    status = f'<div style="font-size: 13px; color: {MUTED}; margin-top: 4px;">{status_line}</div>' if status_line else ""
    return f"""
      <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="margin: 0 0 10px;">
        <tr><td bgcolor="#ffffff" style="background-color: #ffffff; border-left: 5px solid {accent}; border-radius: 8px; padding: 12px 14px; font-family: {FONT};">
          <div style="font-size: 16px; font-weight: 700; color: {INK};">{star}{title}{price}</div>
          {desc}{status}
        </td></tr>
      </table>"""


def _summary(groups: List[Dict[str, Any]]) -> str:
    added = sum(len(g["added"]) + sum(1 for i in g["purchased"] if i.get("was_new")) for g in groups)
    bought = sum(len(g["purchased"]) for g in groups)
    parts = []
    if added:
        parts.append(f"{added} new idea{'s' if added != 1 else ''}")
    if bought:
        parts.append(f"{bought} gift{'s' if bought != 1 else ''} bought")
    return " and ".join(parts)


def render_digest(recipient_name: str, groups: List[Dict[str, Any]], event: Dict[str, Any],
                  site: str, unsubscribe_url: str) -> Tuple[str, str, str]:
    summary = _summary(groups)
    if len(groups) == 1:
        subject = f"🎄 {_possessive(groups[0]['owner_name'])} wishlist: {summary}"
    else:
        subject = f"🎄 Secret Santa update: {summary}"

    html_sections = []
    text_lines = [f"Hi {recipient_name},", "", f"Here's what's new on the wishlists you follow ({summary}).", ""]

    for g in groups:
        owner = g["owner_name"]
        list_label = f"{_possessive(owner)} wishlist"
        if g["is_child"] and g.get("parent_name"):
            list_label += f" (looked after by {g['parent_name']})"
        list_url = f"{site}/#wishlist/{g['owner_id']}" if site else ""

        section = [f"""
        <h2 style="margin: 22px 0 10px; font-family: Georgia, 'Times New Roman', serif; font-size: 19px; color: {GREEN};">
          🎁 {_e(list_label)}
        </h2>"""]
        text_lines.append(f"🎁 {list_label.upper()}")

        if g["added"]:
            section.append(f'<div style="font-size: 14px; font-weight: 700; color: {MUTED}; text-transform: uppercase; letter-spacing: 1px; margin: 4px 0 8px;">✨ New on the list</div>')
            text_lines.append("✨ New on the list:")
            for item in g["added"]:
                by = f"Added by {_e(item['added_by'])}" if item.get("added_by") else ""
                section.append(_item_html(item, by, GOLD))
                line = f"  • {item['title']}" + (f" — {item['price']}" if item.get("price") else "")
                text_lines.append(line)
                if _safe_link(item.get("url", "")):
                    text_lines.append(f"    {item['url']}")

        if g["purchased"]:
            section.append(f'<div style="font-size: 14px; font-weight: 700; color: {MUTED}; text-transform: uppercase; letter-spacing: 1px; margin: 14px 0 8px;">✅ Already bought</div>')
            text_lines.append("✅ Already bought (so you don't buy it twice):")
            for item in g["purchased"]:
                prefix = "✨ New idea, already bought" if item.get("was_new") else "Bought"
                section.append(_item_html(item, f"{prefix} by <strong>{_e(item['buyer_name'])}</strong>, so cross it off your list!", GREEN))
                text_lines.append(f"  • {item['title']} ({'new idea, ' if item.get('was_new') else ''}bought by {item['buyer_name']})")
            section.append(f"""
              <div style="background-color: {LIGHT_GREEN}; border-radius: 8px; padding: 10px 14px; font-size: 13px; line-height: 19px; color: {GREEN}; margin: 4px 0 10px;">
                🤫 <strong>Shhh!</strong> {_e(owner)} can't see what's been bought. Keep it a surprise!
              </div>""")

        if list_url:
            section.append(_button(f"View {_possessive(owner)} wishlist →", list_url))
            text_lines.append(f"View the list: {list_url}")
        text_lines.append("")
        html_sections.append("".join(section))

    intro = (f'<p style="margin: 0 0 6px;">Hi {_e(recipient_name)} 👋</p>'
             f'<p style="margin: 0 0 4px;">Here\'s what\'s new on the wishlists you follow: <strong>{_e(summary)}</strong>.</p>')
    body_html = intro + "".join(html_sections)
    reason = "You're getting this because you follow these wishlists on Secret Santa."
    html_out = _layout(f"{summary.capitalize()} on the wishlists you follow", "Wishlist news from the North Pole ✨",
                       body_html, event, site, unsubscribe_url, reason)

    text_lines += ["—", reason]
    if site:
        text_lines.append(f"Manage your emails: {site}/#account")
    if unsubscribe_url:
        text_lines.append(f"Unsubscribe from all emails: {unsubscribe_url}")
    return subject, "\n".join(text_lines), html_out


def render_test_email(recipient_name: str, event: Dict[str, Any], site: str, unsubscribe_url: str) -> Tuple[str, str, str]:
    subject = "🎄 Your Secret Santa emails are working!"
    body_html = f"""
      <p style="margin: 0 0 12px;">Hi {_e(recipient_name)} 👋</p>
      <p style="margin: 0 0 12px;">Good news: the elves can reach your inbox! 🧝 This is a test email from Secret Santa.</p>
      <p style="margin: 0 0 12px;">When someone adds a new idea to a wishlist you follow, or marks a gift as bought, you'll get a short
      round-up like this. Changes are bundled together, so you won't get an email for every little thing.</p>
      <div style="background-color: {LIGHT_GREEN}; border-radius: 8px; padding: 12px 14px; font-size: 14px; line-height: 20px; color: {GREEN}; margin: 8px 0 14px;">
        🎅 Once names are drawn, you'll automatically follow the list of the person you're buying for.
      </div>
      {_button("Open Secret Santa →", f"{site}/") if site else ""}"""
    reason = "You asked for this test email from your Secret Santa account page."
    html_out = _layout("The elves can reach your inbox!", "Ho ho ho, it works! 🎅", body_html, event, site, unsubscribe_url, reason)
    text = "\n".join([
        f"Hi {recipient_name},",
        "",
        "Good news: the elves can reach your inbox! This is a test email from Secret Santa.",
        "When someone adds a new idea to a wishlist you follow, or marks a gift as bought, you'll get a short round-up.",
        "Once names are drawn, you'll automatically follow the list of the person you're buying for.",
        "",
        f"Open Secret Santa: {site}/" if site else "",
        f"Unsubscribe from all emails: {unsubscribe_url}" if unsubscribe_url else "",
    ]).rstrip()
    return subject, text, html_out


def render_shared_wishlist(sender_name: str, owner_name: str, is_own: bool, items: List[Dict[str, Any]],
                           event: Dict[str, Any], note: str, can_reply: bool) -> Tuple[str, str, str]:
    """A wishlist emailed to someone outside the app. Items carry no purchase fields at all."""
    heading = f"{sender_name} has sent you this wishlist"
    whose = "their" if is_own else _possessive(owner_name)
    subject = f"🎁 {sender_name} has sent you {whose} wishlist"
    list_title = f"{_possessive(owner_name)} wishlist"
    count = len(items)

    note_html = ""
    if note:
        note_html = f"""
      <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="margin: 0 0 18px;">
        <tr><td bgcolor="#ffffff" style="background-color: #ffffff; border-left: 5px solid {RED}; border-radius: 8px; padding: 12px 16px; font-family: {FONT}; font-size: 15px; line-height: 22px; color: {INK};">
          <div style="font-size: 13px; font-weight: 700; color: {MUTED}; margin-bottom: 4px;">💌 A note from {_e(sender_name)}</div>
          {"<br>".join(_e(line) for line in note.splitlines())}
        </td></tr>
      </table>"""

    top = [i for i in items if i.get("priority") == 2]
    rest = [i for i in items if i.get("priority") != 2]
    sections = [("⭐ Top picks", top, GOLD), ("🎄 Also on the list", rest, GREEN)] if top and rest else [("", items, GOLD)]
    list_html = []
    for label, section_items, accent in sections:
        if label:
            list_html.append(f'<div style="font-size: 14px; font-weight: 700; color: {MUTED}; text-transform: uppercase; letter-spacing: 1px; margin: 14px 0 8px;">{_e(label)}</div>')
        list_html.extend(_item_html(item, "", accent) for item in section_items)

    link_hint = " Tap an underlined title to open its shop link." if any(_safe_link(i.get("url", "")) for i in items) else ""
    body_html = f"""
      <p style="margin: 0 0 16px;">{_e(sender_name)} thought you'd like to see {"their" if is_own else _e(_possessive(owner_name))}
      Christmas wishlist: <strong>{count} gift idea{"s" if count != 1 else ""}</strong>.{link_hint}</p>
      {note_html}
      <h2 style="margin: 8px 0 6px; font-family: Georgia, 'Times New Roman', serif; font-size: 19px; color: {GREEN};">
        🎁 {_e(list_title)}
      </h2>
      {"".join(list_html)}"""

    reply_line = (f"Just reply to this email to get in touch with {sender_name}." if can_reply
                  else f"Replies to this email go to the Secret Santa mailbox, not to {sender_name}.")
    footer_html = (f"{_e(sender_name)} sent you this from their family Secret Santa.<br>\n"
                   f"        {_e(reply_line)} You won't get any more emails unless someone sends you one.")
    html_out = _layout(f"{count} gift idea{'s' if count != 1 else ''} from {list_title}", heading,
                       body_html, event, "", "", "", footer_html=footer_html)

    text_lines = [heading, ""]
    if note:
        text_lines += [f"A note from {sender_name}:", note, ""]
    text_lines += [db.format_wishlist_text(owner_name, items, event), "", "—",
                   f"{sender_name} sent you this from their family Secret Santa. {reply_line}"]
    return subject, "\n".join(text_lines), html_out


def render_unsubscribe_page(state: str, name: str = "", token: str = "") -> str:
    """Small standalone HTML page for the email unsubscribe link (confirm → done / invalid)."""
    if state == "confirm":
        heading = "Stop Secret Santa emails?"
        body = f"""
          <p>Hi {_e(name)}! Click below to stop all Secret Santa notification emails.
          You can turn them back on any time from <strong>My Account</strong>.</p>
          <form method="post" action="/api/email/unsubscribe?token={_e(quote(token))}">
            <button type="submit" style="background: {RED}; color: #fff; border: 0; border-radius: 999px;
              padding: 12px 24px; font-size: 16px; font-weight: 700; cursor: pointer;">Unsubscribe me</button>
          </form>"""
    elif state == "done":
        heading = "You're unsubscribed ❄️"
        body = f"<p>Done, {_e(name)}. You won't get any more notification emails. You can turn them back on any time from <strong>My Account</strong>.</p>"
    else:
        heading = "Link not recognised"
        body = "<p>This unsubscribe link isn't valid any more. Sign in and turn emails off from <strong>My Account</strong>.</p>"
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Secret Santa emails</title></head>
<body style="margin: 0; background: {GREEN}; font-family: {FONT}; color: {INK};">
  <main style="max-width: 480px; margin: 48px auto; background: {CREAM}; border-radius: 16px; overflow: hidden;">
    <div style="background: {RED}; color: #fff; text-align: center; padding: 22px; font-size: 32px; border-bottom: 5px solid {GOLD};">🎄🎁🎄</div>
    <div style="padding: 24px 28px 28px; line-height: 1.55;">
      <h1 style="font-family: Georgia, serif; color: {DARK_RED}; font-size: 22px; margin-top: 0;">{heading}</h1>
      {body}
      <p style="margin-top: 20px;"><a href="/" style="color: {GREEN}; font-weight: 600;">← Back to Secret Santa</a></p>
    </div>
  </main>
</body></html>"""
