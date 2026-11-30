import os
import unittest
from datetime import datetime, timezone, timedelta

import database as db
import notifications as notif

TEST_DB = "test_notifications.db"


def later(minutes):
    return datetime.now(timezone.utc) + timedelta(minutes=minutes)


class NotificationTestBase(unittest.TestCase):
    def setUp(self):
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(TEST_DB + suffix):
                os.remove(TEST_DB + suffix)
        db.init_db(TEST_DB)
        self._env = {k: os.environ.get(k) for k in
                     ("SMTP_HOST", "SMTP_FROM", "SITE_URL", "NOTIFY_DELAY_MINUTES", "NOTIFY_MAX_WAIT_MINUTES")}
        os.environ.update({
            "SMTP_HOST": "smtp.test.invalid",
            "SMTP_FROM": "Secret Santa <santa@example.com>",
            "SITE_URL": "https://santa.example.com",
            "NOTIFY_DELAY_MINUTES": "5",
            "NOTIFY_MAX_WAIT_MINUTES": "30",
        })
        notif._test_email_last_sent.clear()
        notif._share_email_sends.clear()

        mk = lambda u, consent=True: db.create_user(  # noqa: E731
            u, u.title(), "password123", db_path=TEST_DB,
            email=f"{u}@example.com" if consent is not None else "", notify_consent=bool(consent))
        self.alice = mk("alice")             # list owner
        self.bob = mk("bob")                 # follower, consents
        self.carol = mk("carol")             # follower, consents
        self.dave = mk("dave", consent=False)  # follower with email but no consent
        self.erin = mk("erin", consent=None)   # no email at all

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(TEST_DB + suffix):
                os.remove(TEST_DB + suffix)

    def outbox(self):
        conn = db.get_db_connection(TEST_DB)
        try:
            return [dict(r) for r in conn.execute("SELECT * FROM email_outbox ORDER BY id")]
        finally:
            conn.close()

    def pending_events(self):
        conn = db.get_db_connection(TEST_DB)
        try:
            return [dict(r) for r in conn.execute("SELECT * FROM notification_events ORDER BY id")]
        finally:
            conn.close()

    def follow_all(self, target):
        for u in (self.bob, self.carol, self.dave, self.erin):
            notif.follow(u["id"], target["id"], db_path=TEST_DB)


class TestRecordingAndPrivacy(NotificationTestBase):
    def test_only_consenting_followers_with_email_are_notified(self):
        self.follow_all(self.alice)
        item = db.add_wishlist_item(self.alice["id"], "Scarf", db_path=TEST_DB)
        self.assertEqual(notif.record_item_added(item["id"], self.alice["id"], db_path=TEST_DB), 2)
        self.assertEqual({e["recipient_id"] for e in self.pending_events()}, {self.bob["id"], self.carol["id"]})

    def test_owner_and_actor_never_notified_about_purchase(self):
        self.follow_all(self.alice)
        with self.assertRaises(ValueError):
            notif.follow(self.alice["id"], self.alice["id"], db_path=TEST_DB)

        item = db.add_wishlist_item(self.alice["id"], "Scarf", db_path=TEST_DB)
        db.toggle_purchase_item(item["id"], self.bob["id"], db_path=TEST_DB)
        notif.record_item_purchased(item["id"], self.bob["id"], db_path=TEST_DB)
        recipients = {e["recipient_id"] for e in self.pending_events()}
        self.assertEqual(recipients, {self.carol["id"]}, "Only Carol: not Alice (owner), not Bob (buyer)")

        self.assertEqual(notif.process_due(now=later(10), db_path=TEST_DB), 1)
        mails = self.outbox()
        self.assertEqual([m["to_address"] for m in mails], ["carol@example.com"])
        self.assertNotIn("alice@example.com", [m["to_address"] for m in mails])
        self.assertIn("Bought by <strong>Bob</strong>", mails[0]["html_body"])
        self.assertEqual(mails[0]["subject"], "🎄 Alice's wishlist: 1 gift bought")
        self.assertIn("Alice can't see what's been bought", mails[0]["html_body"])

    def test_owner_cannot_receive_their_own_purchases_even_if_row_forged(self):
        # Defence in depth: even a bogus event addressed to the owner is dropped at digest time
        item = db.add_wishlist_item(self.alice["id"], "Scarf", db_path=TEST_DB)
        db.toggle_purchase_item(item["id"], self.bob["id"], db_path=TEST_DB)
        conn = db.get_db_connection(TEST_DB)
        with conn:
            conn.execute(
                "INSERT INTO notification_events (recipient_id, kind, target_user_id, item_id, actor_id, created_at) "
                "VALUES (?, 'item_purchased', ?, ?, ?, ?)",
                (self.alice["id"], self.alice["id"], item["id"], self.bob["id"], later(-60).isoformat()))
        conn.close()
        self.assertEqual(notif.process_due(db_path=TEST_DB), 0)
        self.assertEqual(self.outbox(), [])

    def test_disabled_without_smtp_config(self):
        os.environ.pop("SMTP_HOST")
        self.follow_all(self.alice)
        item = db.add_wishlist_item(self.alice["id"], "Scarf", db_path=TEST_DB)
        self.assertEqual(notif.record_item_added(item["id"], self.alice["id"], db_path=TEST_DB), 0)
        self.assertEqual(notif.send_pending(db_path=TEST_DB), (0, 0))

    def test_unfollow_and_consent_withdrawal_drop_pending(self):
        self.follow_all(self.alice)
        item = db.add_wishlist_item(self.alice["id"], "Scarf", db_path=TEST_DB)
        notif.record_item_added(item["id"], self.alice["id"], db_path=TEST_DB)
        notif.unfollow(self.bob["id"], self.alice["id"], db_path=TEST_DB)
        notif.update_settings(self.carol["id"], "carol@example.com", False, db_path=TEST_DB)
        self.assertEqual(self.pending_events(), [])


class TestDigests(NotificationTestBase):
    def test_batching_debounce_and_undo(self):
        notif.follow(self.bob["id"], self.alice["id"], db_path=TEST_DB)
        notif.follow(self.bob["id"], self.carol["id"], db_path=TEST_DB)

        i1 = db.add_wishlist_item(self.alice["id"], "Headphones", "Over-ear", "https://example.com/hp", "£80", 2, db_path=TEST_DB)
        i2 = db.add_wishlist_item(self.alice["id"], "Socks", db_path=TEST_DB)
        i3 = db.add_wishlist_item(self.carol["id"], "Book", db_path=TEST_DB)
        for i, owner in ((i1, self.alice), (i2, self.alice), (i3, self.carol)):
            notif.record_item_added(i["id"], owner["id"], db_path=TEST_DB)

        # Carol buys Alice's socks, then changes her mind: the notification is cancelled
        db.toggle_purchase_item(i2["id"], self.carol["id"], db_path=TEST_DB)
        notif.record_item_purchased(i2["id"], self.carol["id"], db_path=TEST_DB)
        db.toggle_purchase_item(i2["id"], self.carol["id"], db_path=TEST_DB)
        notif.cancel_item_purchased(i2["id"], db_path=TEST_DB)

        # Still inside the quiet period: nothing sent yet
        self.assertEqual(notif.process_due(now=later(2), db_path=TEST_DB), 0)

        # After the quiet period: ONE email covering both lists
        self.assertEqual(notif.process_due(now=later(6), db_path=TEST_DB), 1)
        mail = self.outbox()[0]
        self.assertEqual(mail["to_address"], "bob@example.com")
        self.assertEqual(mail["subject"], "🎄 Secret Santa update: 3 new ideas")
        for text in ("Headphones", "Socks", "Book", "Alice&#x27;s wishlist", "Carol&#x27;s wishlist",
                     "https://santa.example.com/#wishlist/"):
            self.assertIn(text, mail["html_body"])
        self.assertNotIn("bought", mail["text_body"].lower())
        self.assertIn("unsubscribe?token=", mail["unsubscribe_url"])
        self.assertEqual(self.pending_events(), [])

    def test_max_wait_prevents_starvation(self):
        notif.follow(self.bob["id"], self.alice["id"], db_path=TEST_DB)
        item = db.add_wishlist_item(self.alice["id"], "Scarf", db_path=TEST_DB)
        notif.record_item_added(item["id"], self.alice["id"], db_path=TEST_DB)
        conn = db.get_db_connection(TEST_DB)
        with conn:  # pretend the oldest event is 31 minutes old and activity is ongoing
            conn.execute("UPDATE notification_events SET created_at = ?", (later(-31).isoformat(),))
            conn.execute(
                "INSERT INTO notification_events (recipient_id, kind, target_user_id, item_id, actor_id, created_at) "
                "VALUES (?, 'item_added', ?, ?, ?, ?)",
                (self.bob["id"], self.alice["id"], item["id"], self.alice["id"], later(0).isoformat()))
        conn.close()
        self.assertEqual(notif.process_due(db_path=TEST_DB), 1)
        self.assertEqual(self.outbox()[0]["subject"], "🎄 Alice's wishlist: 1 new idea")

    def test_html_is_escaped_and_unsafe_links_dropped(self):
        notif.follow(self.bob["id"], self.alice["id"], db_path=TEST_DB)
        item = db.add_wishlist_item(self.alice["id"], "<script>alert(1)</script>", "<b>x</b>",
                                    "javascript:alert(1)", db_path=TEST_DB)
        notif.record_item_added(item["id"], self.alice["id"], db_path=TEST_DB)
        notif.process_due(now=later(10), db_path=TEST_DB)
        body = self.outbox()[0]["html_body"]
        self.assertNotIn("<script>", body)
        self.assertIn("&lt;script&gt;", body)
        self.assertNotIn("javascript:", body)

    def test_parent_edits_child_list_shows_added_by(self):
        kid = db.create_child(self.alice["id"], "Kiddo", db_path=TEST_DB)
        notif.follow(self.bob["id"], kid["id"], db_path=TEST_DB)
        item = db.add_wishlist_item(kid["id"], "Bike", db_path=TEST_DB)
        notif.record_item_added(item["id"], self.alice["id"], db_path=TEST_DB)
        notif.process_due(now=later(10), db_path=TEST_DB)
        mail = self.outbox()[0]
        self.assertIn("Kiddo&#x27;s wishlist (looked after by Alice)", mail["html_body"])
        self.assertIn("Added by Alice", mail["html_body"])


    def test_item_added_and_bought_in_same_digest_listed_once(self):
        notif.follow(self.carol["id"], self.alice["id"], db_path=TEST_DB)
        item = db.add_wishlist_item(self.alice["id"], "Cookbook", db_path=TEST_DB)
        notif.record_item_added(item["id"], self.alice["id"], db_path=TEST_DB)
        db.toggle_purchase_item(item["id"], self.bob["id"], db_path=TEST_DB)
        notif.record_item_purchased(item["id"], self.bob["id"], db_path=TEST_DB)
        notif.process_due(now=later(10), db_path=TEST_DB)
        mail = self.outbox()[0]
        self.assertEqual(mail["subject"], "🎄 Alice's wishlist: 1 new idea and 1 gift bought")
        self.assertEqual(mail["html_body"].count(">Cookbook<"), 1)
        self.assertIn("New idea, already bought by <strong>Bob</strong>", mail["html_body"])
        self.assertNotIn("New on the list", mail["html_body"])


class TestAutoSubscribe(NotificationTestBase):
    def test_draw_auto_follow_and_reset(self):
        kid = db.create_child(self.bob["id"], "Kiddo", db_path=TEST_DB)
        db.update_event_settings("Family", "", "", "", avoid_household=False, db_path=TEST_DB)
        notif.follow(self.carol["id"], self.alice["id"], db_path=TEST_DB)  # a manual follow to keep
        db.perform_secret_santa_draw(db_path=TEST_DB)
        notif.auto_subscribe_for_draw(db_path=TEST_DB)

        for user in (self.alice, self.bob, self.carol):
            recipient = db.get_user_assignment(user["id"], db_path=TEST_DB)["receiver_id"]
            following = {f["target_user_id"] for f in notif.list_following(user["id"], db_path=TEST_DB)}
            self.assertIn(recipient, following, f"{user['username']} should follow their recipient")

        # Parent follows their child's recipient
        kid_recipient = db.get_user_assignment(kid["id"], db_path=TEST_DB)["receiver_id"]
        if kid_recipient != self.bob["id"]:
            self.assertIn(kid_recipient, {f["target_user_id"] for f in notif.list_following(self.bob["id"], db_path=TEST_DB)})

        # Dave never consented: no auto-follow
        self.assertEqual(notif.list_following(self.dave["id"], db_path=TEST_DB), [])

        # Reset removes draw follows but keeps manual ones
        db.reset_secret_santa_draw(db_path=TEST_DB)
        notif.remove_draw_subscriptions(db_path=TEST_DB)
        self.assertEqual([f["target_user_id"] for f in notif.list_following(self.carol["id"], db_path=TEST_DB)],
                         [self.alice["id"]])
        self.assertEqual(notif.list_following(self.alice["id"], db_path=TEST_DB), [])

    def test_consenting_after_draw_auto_follows(self):
        db.perform_secret_santa_draw(db_path=TEST_DB)
        notif.auto_subscribe_for_draw(db_path=TEST_DB)
        self.assertEqual(notif.list_following(self.dave["id"], db_path=TEST_DB), [])
        notif.update_settings(self.dave["id"], "dave@example.com", True, db_path=TEST_DB)
        recipient = db.get_user_assignment(self.dave["id"], db_path=TEST_DB)["receiver_id"]
        self.assertEqual([(f["target_user_id"], f["source"]) for f in notif.list_following(self.dave["id"], db_path=TEST_DB)],
                         [(recipient, "draw")])


class TestSharedWishlistEmail(NotificationTestBase):
    def add_items(self):
        for title, prio in (("Lego set", 2), ("Fluffy socks", 1)):
            db.add_wishlist_item(self.alice["id"], title, "Size M\nBlue please", "https://shop.example/x", "£20", prio, db_path=TEST_DB)

    def test_sends_without_purchase_status_and_with_reply_to(self):
        self.add_items()
        items = db.get_wishlist(self.alice["id"], self.bob["id"], db_path=TEST_DB)
        db.toggle_purchase_item(items[0]["id"], self.bob["id"], db_path=TEST_DB)

        address = notif.send_wishlist_email(self.alice["id"], self.alice["id"], " Grandma@Example.COM ",
                                            "Hi Gran <3\nLove A", db_path=TEST_DB)
        self.assertEqual(address, "Grandma@example.com")
        [row] = self.outbox()
        self.assertIsNone(row["recipient_id"])
        self.assertEqual(row["subject"], "🎁 Alice has sent you their wishlist")
        self.assertIn("Alice has sent you this wishlist", row["html_body"])
        self.assertIn("Alice has sent you this wishlist", row["text_body"])
        self.assertIn("Hi Gran &lt;3<br>Love A", row["html_body"])
        for body in (row["html_body"], row["text_body"]):
            self.assertIn("Lego set", body)
            self.assertIn("Fluffy socks", body)
            self.assertNotIn("Bob", body)
            for word in ("bought", "Bought", "urchased"):
                self.assertNotIn(word, body)
        self.assertIsNone(row["unsubscribe_url"])
        self.assertNotIn("#account", row["html_body"])

        sent = []
        notif.send_pending(sender=sent.append, db_path=TEST_DB)
        self.assertEqual(sent[0]["Reply-To"], "Alice <alice@example.com>")
        self.assertEqual(sent[0]["To"], "Grandma@example.com")

    def test_child_list_and_no_reply_to_without_email(self):
        child = db.create_child(self.erin["id"], "Tiny Tim", db_path=TEST_DB)
        child_id = child["id"]
        db.add_wishlist_item(child_id, "Train set", "", "", "", 1, db_path=TEST_DB)
        notif.send_wishlist_email(self.erin["id"], child_id, "aunt@example.com", db_path=TEST_DB)
        [row] = self.outbox()
        self.assertEqual(row["subject"], "🎁 Erin has sent you Tiny Tim's wishlist")
        self.assertIsNone(row["reply_to"])
        self.assertIn("not to Erin", row["text_body"])

    def test_validation_and_rate_limit(self):
        with self.assertRaises(ValueError):
            notif.send_wishlist_email(self.alice["id"], self.alice["id"], "x@example.com", db_path=TEST_DB)  # empty list
        self.add_items()
        for bad in ("", "not-an-email", "a@b.com\nBcc: evil@example.com"):
            with self.assertRaises(ValueError):
                notif.send_wishlist_email(self.alice["id"], self.alice["id"], bad, db_path=TEST_DB)
        with self.assertRaises(ValueError):
            notif.send_wishlist_email(self.alice["id"], self.alice["id"], "x@example.com", "x" * 1001, db_path=TEST_DB)
        for _ in range(notif.SHARE_EMAIL_LIMIT):
            notif.send_wishlist_email(self.alice["id"], self.alice["id"], "x@example.com", db_path=TEST_DB)
        with self.assertRaises(ValueError):
            notif.send_wishlist_email(self.alice["id"], self.alice["id"], "x@example.com", db_path=TEST_DB)
        os.environ.pop("SMTP_HOST")
        with self.assertRaises(ValueError):
            notif.send_wishlist_email(self.bob["id"], self.alice["id"], "x@example.com", db_path=TEST_DB)


class TestSettingsAndSending(NotificationTestBase):
    def test_settings_validation_and_unsubscribe(self):
        with self.assertRaises(ValueError):
            notif.update_settings(self.erin["id"], "", True, db_path=TEST_DB)
        with self.assertRaises(ValueError):
            notif.update_settings(self.erin["id"], "not-an-email", False, db_path=TEST_DB)
        s = notif.update_settings(self.erin["id"], " Erin@Example.COM ", True, db_path=TEST_DB)
        self.assertEqual(s["email"], "Erin@example.com")
        self.assertTrue(s["notify_consent"])
        self.assertIsNotNone(s["notify_consent_at"])

        conn = db.get_db_connection(TEST_DB)
        token = conn.execute("SELECT email_token FROM users WHERE id = ?", (self.erin["id"],)).fetchone()[0]
        conn.close()
        self.assertIsNone(notif.unsubscribe_by_token("bogus", db_path=TEST_DB))
        self.assertEqual(notif.unsubscribe_by_token(token, db_path=TEST_DB), "Erin")
        self.assertFalse(notif.get_settings(self.erin["id"], db_path=TEST_DB)["notify_consent"])

    def test_send_pending_builds_multipart_message_and_retries(self):
        notif.queue_test_email(self.bob["id"], db_path=TEST_DB)
        with self.assertRaises(ValueError):  # cooldown
            notif.queue_test_email(self.bob["id"], db_path=TEST_DB)

        sent = []
        self.assertEqual(notif.send_pending(sender=sent.append, db_path=TEST_DB), (1, 0))
        msg = sent[0]
        self.assertEqual(msg["To"], "bob@example.com")
        self.assertEqual(msg["From"], "Secret Santa <santa@example.com>")
        self.assertEqual(msg["Subject"], "🎄 Your Secret Santa emails are working!")
        self.assertIn("List-Unsubscribe=One-Click", msg["List-Unsubscribe-Post"])
        self.assertTrue(msg["List-Unsubscribe"].startswith("<https://santa.example.com/api/email/unsubscribe?token="))
        self.assertEqual(msg.get_content_type(), "multipart/alternative")
        self.assertEqual([p.get_content_type() for p in msg.iter_parts()], ["text/plain", "text/html"])
        self.assertEqual(self.outbox()[0]["status"], "sent")

        # Failures back off and eventually give up
        notif.queue_test_email(self.carol["id"], db_path=TEST_DB)

        def boom(_msg):
            raise OSError("connection refused")
        now = later(0)
        for attempt in range(1, notif.MAX_SEND_ATTEMPTS + 1):
            self.assertEqual(notif.send_pending(sender=boom, now=now, db_path=TEST_DB), (0, 1))
            row = self.outbox()[1]
            self.assertEqual(row["attempts"], attempt)
            self.assertIn("connection refused", row["last_error"])
            self.assertEqual(notif.send_pending(sender=boom, now=now, db_path=TEST_DB), (0, 0), "waits for backoff")
            now = datetime.fromisoformat(row["next_attempt_at"]) + timedelta(seconds=1)
        self.assertEqual(self.outbox()[1]["status"], "failed")
        status = notif.get_outbox_status(db_path=TEST_DB)
        self.assertEqual((status["sent"], status["failed"]), (1, 1))

    def test_test_email_requires_address_and_config(self):
        with self.assertRaises(ValueError):
            notif.queue_test_email(self.erin["id"], db_path=TEST_DB)
        os.environ.pop("SMTP_HOST")
        with self.assertRaises(ValueError):
            notif.queue_test_email(self.carol["id"], db_path=TEST_DB)


if __name__ == "__main__":
    unittest.main()
