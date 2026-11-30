# 🎄 Family Secret Santa

A simple, private, self-hosted Secret Santa web application designed specifically for families and homelab environments (e.g. Proxmox LXC/VM with Caddy as the reverse proxy).

Built with **native Modern Web Standards** following [Google Chrome's Modern Web Guidance](https://github.com/GoogleChrome/modern-web-guidance) and backed by a lightweight, zero-configuration **SQLite** database.

---

## ✨ Features

- **User Accounts & Roles:**
  - Simple registration & login with secure password hashing (`PBKDF2-HMAC-SHA256`).
  - The first family member to register automatically becomes the **Organiser**.
  - **Account lockout:** 5 failed sign-in attempts lock an account for 30 minutes. The organiser can unlock it sooner from the Organiser page.
  - **Password resets:** the organiser can reset anyone's password to a one-time temporary password. That person must choose a new password the next time they sign in. Everyone can change their own password under **My Account** (click your name in the header).
- **Children (managed profiles):**
  - Any signed-in parent can add any number of children from the **Children** page. Children have no login; the parent adds, edits and removes items on their wishlists.
  - Each child can be individually **included in or excluded from the draw**. Excluded children still have a wishlist the family can shop from.
  - If a child is in the draw, the parent sees who that child is buying for and shops on their behalf.
  - Because children never log in, the managing parent *can* see which of their child's items have been bought.
- **Wishlist Management:**
  - Add items with titles, details, size/color notes, store links, price estimates, and priority ratings.
  - Edit or delete items anytime.
  - **Share as Text:** copy your list (or your child's list) as neatly formatted plain text to paste into a chat or email, or download it as a `.txt` file. Top picks are listed first, with prices, notes and links. The text never shows what has been bought.
  - **Email it to anyone:** when email is set up, the same dialog can send the list to any address (a grandparent, say) as a festive email headed *"[your name] has sent you this wishlist"*, with an optional message. Replies go to your saved email address. Purchase status is never included.
- **Email Notifications (optional):**
  - Users can add an email address and opt in to notifications, either at registration or under **My Account**.
  - **Follow** any family member's wishlist (🔔 button on their list) to get emails when new ideas are added or items are marked as bought.
  - When names are drawn, everyone who opted in automatically follows their recipient's list, and parents follow their children's recipients.
  - Changes are bundled into one festive HTML email (with a plain-text version) after a few quiet minutes. Un-marking a purchase within that window cancels its email.
  - Nobody can see who follows their list, and a list's owner is never emailed about purchases on it. Every email has a one-click unsubscribe link.
- **Strict Secret Santa Privacy Shield:**
  - Users can view any other family member's wishlist and mark items as **Purchased** (or unmark if bought by mistake).
  - **The owner of the wishlist NEVER sees which items have been purchased or who bought them.** This privacy is enforced strictly at the database/API level, so even inspecting network traffic will never spoil the surprise!
  - Other family members can see what has already been purchased, preventing duplicate gifts.
- **Fair & Guaranteed Secret Santa Draw:**
  - Uses a single-cycle derangement algorithm (Hamiltonian cycle): $P(i) \neq i$.
  - Everyone gives exactly one gift and receives exactly one gift.
  - No one is ever assigned to themselves.
  - Eliminates isolated two-person closed loops.
  - Even the organiser does not see other members' matches in the UI, keeping the secret safe for everyone.
  - Children are never assigned their own parent. With **Keep households apart** (organiser setting, on by default) nobody is matched within their household (parent + their children).
  - Only people marked "in the draw" take part; the organiser can include/exclude anyone, parents can include/exclude their own children. Inclusion is locked once names are drawn (reset the draw to change it).
- **Modern Web Standards (Google Chrome Modern Web Guidance):**
  - Native `<dialog>` elements for modals (`showModal()` & `close()`) with native `::backdrop` styling.
  - Modern CSS: CSS Custom Properties, fluid `clamp()` typography, CSS Grid & Flexbox, and CSS `:has()` relational selectors.
  - Accessible form validation with `:user-invalid`.
  - Automatic Light & Dark mode support via `color-scheme: light dark`.
  - Native **View Transitions API** for silky smooth state changes.
  - Screen reader accessibility with live announcements (`aria-live="polite"`).
  - Zero heavy frontend dependencies (no bloated JS bundles, no complex compilation step).

---

## 🚀 Quick Start (Local Run)

The application has **zero external package dependencies** — it runs directly with Python 3.8+ using only Python standard library modules (`http.server`, `sqlite3`, `hashlib`, `secrets`, `json`).

```bash
# 1. Clone or navigate to the directory
cd SecretSanta

# 2. Start the server
python3 server.py
```

Open your browser at **[http://localhost:8082](http://localhost:8082)**.

The first account you register will automatically be given the `organiser` role.

---

## 🧪 Running Automated Tests

Run the test suites for database logic and end-to-end API flows:

```bash
# Database unit tests (matching fairness, privacy rules, CRUD)
python3 test_database.py

# Full API & server integration tests
python3 test_server.py

# Email notifications: privacy rules, batching, auto-follow, SMTP outbox
python3 test_notifications.py
```

---

## 🏠 Homelab Deployment: Dedicated Proxmox LXC + Nginx Proxy Manager (NPM)

Target External Host: **`santa.xoric.co.uk`**

### 1. Create the Dedicated Proxmox LXC Container
1. In Proxmox VE, create a new LXC container:
   - **Template:** Debian 12 (Bookworm) or Ubuntu 24.04/22.04 LTS.
   - **Resources:** 1 Core, 512 MB RAM, 4 GB Disk (plenty of room for SQLite and logs).
   - **Network:** Assign a static internal IP (e.g., `192.168.1.50/24`) with your gateway and DNS.
2. Start the LXC container and open its console.

### 2. Install Secret Santa in the LXC Container
In your LXC terminal:

```bash
# 1. Ensure git & python3 are installed
apt update && apt install -y git python3

# 2. Clone the repository into /opt/secretsanta
git clone https://github.com/Xoric82/SecretSanta.git /opt/secretsanta
cd /opt/secretsanta

# 3. Create persistent data directory and set permissions
mkdir -p /opt/secretsanta/data
chown -R www-data:www-data /opt/secretsanta

# 4. (Optional but recommended) Set a family registration passcode in .env
# This prevents random internet strangers from registering!
cp .env.example .env
nano .env  # set REGISTRATION_PASSPHRASE=YourSecretPasscode
chown www-data:www-data .env
chmod 600 .env

# 5. Install and enable the systemd service
cp /opt/secretsanta/secretsanta.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now secretsanta

# 6. Verify it's active and listening on port 8082
systemctl status secretsanta
```

The service is now running in the background and listening on port `8082`.

---

### 3. Route via Nginx Proxy Manager (NPM)

Open your Nginx Proxy Manager web admin dashboard:

1. Go to **Hosts** &rarr; **Proxy Hosts** &rarr; click **Add Proxy Host**.
2. **Details Tab**:
   - **Domain Names:** `santa.xoric.co.uk`
   - **Scheme:** `http`
   - **Forward Hostname / IP:** `<LXC-IP>` (e.g. `192.168.1.50` or container hostname)
   - **Forward Port:** `8082`
   - **Cache Assets:** `ON` (optional, improves performance)
   - **Block Common Exploits:** `ON`
   - **Websockets Support:** `ON`
3. **SSL Tab**:
   - **SSL Certificate:** *Request a new SSL Certificate*
   - **Force SSL:** `ON`
   - **HTTP/2 Support:** `ON`
   - **HSTS Enabled:** `ON`
   - Enter your email and agree to Let's Encrypt ToS.
4. Click **Save**.

Your family can now visit **`https://santa.xoric.co.uk`** securely from any phone, tablet, or PC!

---

### Alternative: Caddy Reverse Proxy Configuration

If routing through Caddy instead of NPM, add this block to your `/etc/caddy/Caddyfile`:

```caddyfile
santa.xoric.co.uk {
    reverse_proxy 127.0.0.1:8082 {
        header_up Host {host}
        header_up X-Real-IP {remote_host}
        header_up X-Forwarded-For {remote_host}
        header_up X-Forwarded-Proto {scheme}
    }

    header {
        Strict-Transport-Security "max-age=31536000; includeSubDomains; preload"
        X-Content-Type-Options "nosniff"
        X-Frame-Options "SAMEORIGIN"
        Referrer-Policy "strict-origin-when-cross-origin"
    }

    encode zstd gzip
}
```

Reload Caddy:
```bash
sudo systemctl reload caddy
```

Caddy will automatically provision and renew Let's Encrypt / ZeroSSL TLS certificates.

---

## 📧 Email Notifications Setup (Purelymail)

Email is off until `SMTP_HOST` is set. Add the following to `/opt/secretsanta/.env` (or your Docker `.env`), then restart the service:

```bash
SITE_URL=https://santa.xoric.co.uk
SMTP_HOST=smtp.purelymail.com
SMTP_PORT=465
SMTP_USERNAME=santa@xoric.co.uk
SMTP_PASSWORD=<your Purelymail app password>
SMTP_FROM=Secret Santa <santa@xoric.co.uk>
```

- Port `465` uses TLS from the start. If your network blocks 465, use `SMTP_PORT=587`, which switches to STARTTLS automatically.
- Keep `.env` readable only by the service user (`chmod 600 .env`), because it now holds the mail password.
- To check delivery, sign in, open **My Account**, save your email, and click **Send test email**. The organiser also sees sent, waiting and failed counts there, plus the last SMTP error.
- **Deliverability:** make sure `xoric.co.uk` has the SPF, DKIM and DMARC DNS records that Purelymail's domain setup page lists. Without them, Gmail and Outlook are likely to put these emails in spam.

---

## 🔑 Account Recovery (Command Line)

If the **organiser** is locked out or forgets their password, nobody can reset it from the web UI, so use `manage.py` on the server:

```bash
# Proxmox LXC / systemd install
cd /opt/secretsanta
sudo -u www-data SECRETSANTA_DB=/opt/secretsanta/data/secretsanta.db python3 manage.py list
sudo -u www-data SECRETSANTA_DB=/opt/secretsanta/data/secretsanta.db python3 manage.py unlock alice
sudo -u www-data SECRETSANTA_DB=/opt/secretsanta/data/secretsanta.db python3 manage.py reset-password alice

# Docker
docker exec secretsanta python manage.py reset-password alice
```

`reset-password` prints a temporary password. The user must replace it the first time they sign in.

---

## 🔒 Security & Privacy Details

1. **Wishlist Purchase Secrecy:**
   - The query returning wishlist items dynamically masks purchase information if `viewer_id == target_user_id`:
   ```python
   # Owner never sees purchase status or buyer
   item["is_purchased"] = None
   item["buyer_name"] = None
   ```
   - Owners cannot mark their own wishlist items as purchased.
2. **Password Security:**
   - Passwords hashed with `PBKDF2-HMAC-SHA256` using 100,000 rounds and a 16-byte cryptographically random salt per user.
3. **Session Cookies:**
   - Issued with `HttpOnly`, `SameSite=Lax`, and a 30-day expiration window. The token is only ever sent in the cookie, never in a response body JavaScript could read.
   - `Secure` is added automatically when the request arrived over HTTPS through the reverse proxy (`X-Forwarded-Proto: https`, which Caddy and Nginx Proxy Manager both send). Override this with `COOKIE_SECURE=true|false|auto` in `.env`.
   - API responses are sent with `Cache-Control: no-store`, so assignments and purchase data never sit in a browser or proxy cache.
4. **Login Lockout:**
   - Attempts are counted per account inside a database write transaction, so even simultaneous guesses can't get more than 5 tries. A correct password resets the count. Changing or resetting a password signs that account out on its other devices.
5. **SQLite Concurrency:**
   - Enabled Write-Ahead Logging (`PRAGMA journal_mode = WAL;`) and enforced Foreign Key constraints (`PRAGMA foreign_keys = ON;`) for high concurrency without database lock contention.
