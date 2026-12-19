# Office Tracker (Idle Tracker V2): Project Documentation

Office Tracker is an internal tool for one office. A small Windows client on each employee laptop classifies the
employee as **Active**, **Idle** or **Off Hours** once per second and reports it to one web service. The admin uses that
service's website in a browser, with nothing to install: a live team dashboard, history, reports and on-demand
screenshots.

* **Data** lives in MySQL.
* **Screenshots** live in Cloudinary (the server's disk is never used).
* **Each laptop** keeps a local SQLite copy of its own data, so nothing is lost while the server is unreachable or
  asleep.

> **Replaces V1.** V1 used an employee client → Render relay (`communication_server.py`) → desktop admin over WebSocket
> (`admin_app.py` / `admin_receiver.py`), with SQLite and PNG files on the admin PC. See [Cutover from V1](#10-cutover-from-v1).

---

## 1. Architecture

```mermaid
flowchart LR
    subgraph Laptops["Employee laptops (many)"]
        C["client_app.py<br/>Tkinter · pynput · window titles<br/>1 s poll · 5 s heartbeat"]
        L[("client_data.db<br/>local SQLite copy")]
        C <--> L
    end
    subgraph Render["Render web service (one)"]
        API["FastAPI app<br/>/api/client/* (device token)<br/>/api/admin/* (session cookie)<br/>static admin website"]
    end
    DB[("MySQL<br/>all data, UTC")]
    CL[("Cloudinary<br/>screenshots, authenticated")]
    A["Admin's browser"]

    C -- "HTTPS: register, heartbeat,<br/>sync, screenshot upload" --> API
    API -- "config, capture_now" --> C
    A -- "HTTPS + session cookie" --> API
    API <--> DB
    API -- "upload / delete" --> CL
    A -- "signed image URLs" --> CL
```

**Why FastAPI:**
* **Validation:** every request body is checked by a Pydantic model, which covers input validation for all
  endpoints.
* **Auth:** each route declares its login or device-token check as a dependency, so none can be missed.
* **Sync code:** routes are plain synchronous functions that FastAPI runs in a thread pool, which suits SQLAlchemy's
  pooled connections.
* **Versus aiohttp:** the V1 relay's aiohttp would have needed all of this written by hand. The WebSocket that
  aiohttp was chosen for is gone.

**Other choices:**

| Choice | Reason |
|---|---|
| Plain HTML + JS website | Render needs no build step. |
| Polling (dashboard 4 s, capture state 2 s) instead of Server-Sent Events | Survives Render's proxy and its sleep/wake cycle without long-lived connections. |
| A single Uvicorn worker | Keeps the in-memory rate limiter and the retention job consistent. |

## 2. Folder structure

```
Idle Tracker V1/
├─ client_app.py               Employee client (Windows)
├─ OfficeTrackerClient.spec    PyInstaller build for the client
├─ requirements-client.txt     pynput, Pillow, pyinstaller
├─ render.yaml                 Render Blueprint for the new web service
├─ .env.example                Every server environment variable
├─ PROJECT_DOCUMENTATION.md    This file
├─ server/
│  ├─ requirements.txt         Server dependencies (what Render installs)
│  ├─ alembic.ini              Migrations config (DB_* env vars)
│  ├─ schema.sql               The MySQL schema as plain SQL (generated from the migration)
│  ├─ migrations/              Alembic: env.py, versions/0001_initial.py
│  ├─ app/
│  │  ├─ main.py               App, middleware (HTTPS, headers, body limit), /health, bootstrap, retention task
│  │  ├─ config.py             Settings from environment variables
│  │  ├─ db.py                 Pooled SQLAlchemy engine (UTC sessions, optional TLS)
│  │  ├─ models.py             Tables
│  │  ├─ schemas.py            Request validation (Pydantic)
│  │  ├─ security.py           Argon2 passwords, sessions, device tokens
│  │  ├─ ratelimit.py          Per-device / per-IP sliding windows
│  │  ├─ routers/client_api.py  Client API
│  │  ├─ routers/admin_api.py   Admin API
│  │  └─ services/             captures (state machine), images (validate + Cloudinary),
│  │                           retention, tracker_config
│  ├─ scripts/create_admin.py  Create an admin / reset a password
│  ├─ scripts/import_legacy_sqlite.py  One-time import of the V1 tracker.db
│  └─ static/                  index.html, app.js, app.css (the admin website)
└─ (V1, removed after cutover) communication_server.py, admin_app.py, admin_receiver.py, requirements.txt,
   OfficeTrackerAdmin.spec, OfficeTrackerReceiver.spec
```

## 3. Main flows

### 3.1 Client loop (unchanged behaviour)

Every second the client works out its status:
* **Off Hours:** outside `work_start`–`work_end`.
* **Idle:** no input for `idle_threshold_seconds` (reason "Inactivity"), or the focused window title matches a
  distraction keyword (reason "Distraction: …").
* **Active:** anything else. The reason is "Working: …" when a working keyword matches.

Windows matching a *privacy* keyword are never inspected.

Each status change is written to the local `status_events` table. The seconds spent active or idle are added to the
local `daily_totals` for the laptop's local day. Gaps longer than 5 s, such as sleep, are not counted.

### 3.2 Enrollment (admin approval, no shared secret)

1. On first run the employee types their name. The client calls `POST /api/client/register` with its random
   `device_uid` and receives its own token, which the server stores only as a SHA-256 hash.
2. Until the admin approves the device, every call returns `403 pending_approval`. The client keeps tracking locally
   and re-checks every 30 s.
3. On the **Devices** page the admin approves the device in one of two ways:
   * create a new employee, so two people with the same name get separate records;
   * link it to an existing one, for example someone imported from V1 or a reinstalled laptop.
4. The admin can **revoke** a device at any time, which returns `403 revoked`. Pending junk registrations can be
   rejected (deleted).

### 3.3 Heartbeat (every 5 s)

1. The client sends `POST /api/client/heartbeat` with: status, reason, its local day, today's active/idle totals and
   its version.
2. The server:
   * updates the employee's live status;
   * upserts that day's totals with `GREATEST()`;
   * hands over the oldest pending capture request, if any;
   * replies with `{config, capture_now, capture_request_id}`.
3. The client adopts the config immediately and caches it, so office hours survive restarts while offline.

No server-side ticking is needed: the laptop's own counter is the source of truth.

### 3.4 Offline catch-up sync

```mermaid
sequenceDiagram
    participant C as client_app
    participant S as Server
    participant M as MySQL
    Note over C: server unreachable / asleep / device pending:<br/>events + totals keep accumulating locally,<br/>retries back off 5 s → 300 s with jitter
    C->>S: POST /api/client/heartbeat
    S-->>C: 200 (server reachable again)
    C->>S: POST /api/client/sync/status
    S->>M: MAX(client_event_id), last_totals_day for this device
    S-->>C: {last_event_id, last_event_time, last_totals_day}
    loop batches of 500 events
        C->>S: POST /api/client/sync/upload {events id > last_event_id, totals day >= last_totals_day}
        S->>M: INSERT … ON DUPLICATE KEY (no-op), totals GREATEST()
        S-->>C: {ok, new position}
    end
```

* **Idempotent:** `UNIQUE(device_id, client_event_id)` means a retried or interrupted sync never duplicates a row, and
  totals never shrink.
* **When it runs:** after any delivered heartbeat while something is pending, plus once a minute as a safety net.
* **Cold starts:** Render's free tier sleeps after inactivity. The client's 15 s timeout and backoff ride out the
  first slow request, and the data waits locally meanwhile.

### 3.5 On-demand screenshot (the only kind)

```mermaid
sequenceDiagram
    participant A as Admin (browser)
    participant S as Server
    participant C as client_app
    participant CL as Cloudinary
    A->>S: POST /employees/{id}/capture
    alt employee offline (no heartbeat for 30 s)
        S-->>A: request state = offline
    else
        S-->>A: request state = pending
        C->>S: heartbeat
        S-->>C: capture_now: true, capture_request_id
        Note over S: state = delivered
        alt private window focused (e.g. WhatsApp)
            C->>S: POST /captures/{id}/result {skipped_private}
        else
            Note over C: grab screen → JPEG → local upload queue
            C->>S: POST /api/client/screenshots (base64)
            Note over S: validate size + real PNG/JPEG in memory
            S->>CL: upload (authenticated, folder employee/date)
            S-->>C: 200 → client deletes its local copy
            Note over S: state = captured
        end
    end
    A->>S: poll /employees/{id}/captures and /screenshots (2 s)
```

* **States:** `pending → delivered → captured | failed | skipped_private`. A request also ends as `offline` (at click
  time) or `expired` (no heartbeat within `CAPTURE_TIMEOUT_SECONDS`, default 60 s). A delivered request whose upload
  never arrives in time becomes `failed`.
* **Limits:** one open request per employee, plus a `CAPTURE_COOLDOWN_SECONDS` (30 s) cooldown.
* **Late uploads:** an upload that arrives late, for example after a cold start, still attaches and marks the request
  captured.
* **Images:**
  * The gallery shows signed thumbnail URLs (360×220 crop). Clicking one opens the full image; Download goes through
    the server, which redirects to a signed attachment URL.
  * A retention job runs every 6 h and on demand from Settings. It deletes images older than
    `SCREENSHOT_RETENTION_DAYS` (default 30) from Cloudinary, then their rows.

### 3.6 Admin website

| Page | What it does |
|---|---|
| **Login** | Argon2id hashes. Server-side session behind an HttpOnly + Secure + SameSite=Strict cookie. Logins are throttled. |
| **Dashboard** | Status, reason, last seen and today's active/idle time for everyone. Auto-refreshes every 4 s. Shows a banner when devices are waiting for approval. |
| **Employee** | Live status, Capture Now with request states, screenshot gallery (view/download), last 14 days, status history, devices, rename. |
| **Reports** | Today / This week / This month / Full history / custom range, for everyone or one employee. CSV exports: totals, per-day, and status changes (one employee, shown in local time). |
| **Devices** | Approve (new or existing employee), reject, revoke, re-approve. |
| **Settings** | Idle threshold, work hours, distraction/working/privacy keywords (stored in MySQL, pushed via heartbeat), and screenshot cleanup. |
| **Account** | Change password. This signs out every other session. |

**Time handling:**
* Every stored timestamp is UTC; the browser shows local time.
* `day` values are each laptop's local calendar day.
* Imported V1 daily totals that overlap with a synced device on the same day are never double-counted: reports take
  the larger figure.

## 4. API endpoints

### Client API (`Authorization: Bearer <device token>`)

| Method | Path | Notes |
|---|---|---|
| POST | `/api/client/register` | `{device_uid, name, client_version}`. No auth. Returns `201 {device_token, status: pending}`; `409` if the uid exists. 30/h per IP. |
| POST | `/api/client/heartbeat` | `{status, reason, day, today_active_seconds, today_idle_seconds}` → `{config, capture_now, capture_request_id, server_time}`. 30/min per device. |
| POST | `/api/client/sync/status` | → `{last_event_id, last_event_time, last_totals_day}`. |
| POST | `/api/client/sync/upload` | `{events[≤500], daily_totals[]}` → `{ok, …new position}`. Idempotent. |
| POST | `/api/client/screenshots` | `{client_shot_id, capture_request_id?, reason, taken_at, image_base64}`. PNG/JPEG only, ≤ `MAX_SCREENSHOT_BYTES`. 422 if invalid, 503 if Cloudinary is down. Duplicates are a no-op. |
| POST | `/api/client/captures/{id}/result` | `{result: skipped_private \| failed, detail}`. |

Errors: `401 unknown_device`, `403 pending_approval`, `403 revoked`, `429 rate_limited` (with `Retry-After`).

### Admin API (session cookie; every non-GET must send `X-Requested-With: fetch`)

| Method | Path |
|---|---|
| POST | `/api/admin/login`, `/api/admin/logout`, `/api/admin/change-password` |
| GET | `/api/admin/me` |
| GET | `/api/admin/employees` (dashboard + pending device count) |
| GET / PATCH | `/api/admin/employees/{id}` (detail / rename) |
| GET | `/api/admin/employees/{id}/history?limit&before_id` |
| GET | `/api/admin/employees/{id}/daily?start&end` |
| GET | `/api/admin/employees/{id}/screenshots` (signed thumb/full URLs) |
| GET | `/api/admin/screenshots/{id}/download` (302 to a signed attachment URL) |
| POST | `/api/admin/employees/{id}/capture` |
| GET | `/api/admin/employees/{id}/captures` |
| GET | `/api/admin/devices` |
| POST | `/api/admin/devices/{id}/approve` `{employee_id?}` and `/api/admin/devices/{id}/revoke` |
| DELETE | `/api/admin/devices/{id}` (pending only) |
| GET | `/api/admin/reports/summary?start&end&employee_id&format=json\|csv` |
| GET | `/api/admin/reports/daily?…&format=json\|csv` |
| GET | `/api/admin/reports/history?employee_id&start&end&tz_offset_minutes` (CSV) |
| GET / PUT | `/api/admin/settings` |
| POST | `/api/admin/maintenance/retention` |

### Public routes

* `GET /health` returns `{ok, db, cloudinary}`, or 503 if MySQL is unreachable.
* `GET /` serves the admin website (static files under `/static/`).

## 5. MySQL schema

The full DDL is in [`server/schema.sql`](server/schema.sql), generated from `server/migrations/versions/0001_initial.py`
with `alembic upgrade head --sql`. All tables are InnoDB, utf8mb4.

| Table | Key columns | Constraints / indexes |
|---|---|---|
| `admin_users` | email, password_hash (argon2id), created_at, password_changed_at, last_login_at | UNIQUE(email) |
| `admin_sessions` | token_hash (sha256), admin_id, expires_at, ip_address, user_agent | UNIQUE(token_hash), idx admin_id, idx expires_at |
| `tracker_settings` | single row id=1: idle_threshold_seconds, work_start/end, 3 keyword lists (JSON), updated_by | replaces `tracker_settings.json` |
| `employees` | name, current_status/reason, current_day, last_seen_at, last_ip, last_capture_requested_at | idx name (not unique) |
| `devices` | device_uid, token_hash, reported_name, status (pending/active/revoked), employee_id | UNIQUE(device_uid), UNIQUE(token_hash), idx status, idx employee_id |
| `status_history` | employee_id, device_id, client_event_id, from/to_status, reason, occurred_at | **UNIQUE(device_id, client_event_id)**, idx(employee_id, occurred_at) |
| `daily_summary` | employee_id, device_id, day, active/idle_seconds | UNIQUE(employee_id, device_id, day), idx day |
| `screenshots` | employee_id, device_id, client_shot_id, capture_request_id, taken_at, cloudinary_public_id, cloudinary_url, width, height, bytes | **UNIQUE(device_id, client_shot_id)**, idx(employee_id, taken_at), idx taken_at |
| `capture_requests` | employee_id, device_id, requested_by, status, detail, requested/delivered/completed_at, screenshot_id | idx(employee_id, status) |
| `client_sync_state` | device_id (PK), last_totals_day, last_sync_at | |

Imported V1 rows have `device_id = NULL`. The client's local `client_data.db` keeps `meta`, `status_events`,
`daily_totals` and a short-lived `upload_queue`.

## 6. Environment variables

The full annotated list is in [`.env.example`](.env.example).

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD`, `DB_NAME` | yes | `127.0.0.1`, `3306`, —, —, `office_tracker` | MySQL connection |
| `DB_SSL`, `DB_SSL_CA` | for hosted MySQL | `false`, — | TLS to the database |
| `DB_POOL_SIZE` | | `5` | Connection pool size (plus the same overflow) |
| `CLOUDINARY_CLOUD_NAME`, `CLOUDINARY_API_KEY`, `CLOUDINARY_API_SECRET` | yes | — | Image storage |
| `CLOUDINARY_FOLDER` | | `office-tracker` | Root folder (`<folder>/<employee>/<YYYY-MM-DD>/`) |
| `INITIAL_ADMIN_EMAIL`, `INITIAL_ADMIN_PASSWORD` | first start | — | Create the first admin only while none exists; remove afterwards |
| `SCREENSHOT_RETENTION_DAYS` | | `30` | Retention job |
| `MAX_SCREENSHOT_BYTES` | | `8388608` | Upload size limit |
| `OFFLINE_AFTER_SECONDS` | | `30` | Seconds without a heartbeat before an employee shows as Offline |
| `CAPTURE_TIMEOUT_SECONDS`, `CAPTURE_COOLDOWN_SECONDS` | | `60`, `30` | Capture request timeout and cooldown |
| `SESSION_HOURS` | | `12` | Admin session lifetime |
| `RATE_LIMIT_PER_IP_PER_MINUTE` | | `3000` | Flood ceiling per IP (per-device limits are fixed in `ratelimit.py`) |
| `FORCE_HTTPS`, `COOKIE_SECURE` | | `true`, `true` | Set both to `false` only for local http development |
| `CORS_ALLOWED_ORIGINS` | | empty | The website is same-origin; leave empty |
| `RUN_BACKGROUND_JOBS` | | `true` | Retention loop |

Render sets `PORT` itself. The client has a single build-time value, `DEFAULT_SERVER_URL` in `client_app.py`. The
`OFFICE_TRACKER_SERVER_URL` environment variable overrides it for testing.

## 7. Local development

```bat
python -m venv .venv && .venv\Scripts\activate
pip install -r server\requirements.txt
copy .env.example .env   & rem then edit; for http://localhost set FORCE_HTTPS=false and COOKIE_SECURE=false
rem load .env into the shell (or set the variables by hand), then:
alembic -c server/alembic.ini upgrade head
uvicorn server.app.main:app --reload --port 8000
rem first admin: set INITIAL_ADMIN_* before starting, or:
python -m server.scripts.create_admin --email you@company.com

rem client against the local server (separate shell):
pip install -r requirements-client.txt
set OFFICE_TRACKER_SERVER_URL=http://127.0.0.1:8000
python client_app.py
```

Plain `http://` is accepted by the client only for `localhost` or `127.0.0.1`. Any other server address must be HTTPS.

## 8. Deployment (Render)

1. **MySQL.** Create a MySQL 8 database outside Render, which has no managed MySQL (for example Aiven, Railway or
   your own server). Create a dedicated user with full rights on that one database, and enable TLS if offered
   (`DB_SSL=true`).
2. **Cloudinary.** Create an account and copy the cloud name, API key and secret. No upload preset is needed: the
   server uses signed API uploads.
3. **Web service.** On Render, choose **New → Blueprint**, pick this repo, and apply `render.yaml`. This creates
   `office-tracker-web`. Enter the `sync: false` values: `DB_*`, `CLOUDINARY_*` and `INITIAL_ADMIN_*`.
   * The start command runs `alembic upgrade head` before Uvicorn, so schema changes deploy themselves.
   * Health checks use `/health`.
4. **First login.** Open `https://<service>.onrender.com`, log in, then **remove `INITIAL_ADMIN_PASSWORD`** from
   Render.
5. **Import V1 data** (optional, once). From a machine that can reach the MySQL server, run:
   `python -m server.scripts.import_legacy_sqlite --sqlite "%USERPROFILE%\.office_tracker_admin\tracker.db"`
   * It opens the SQLite file read-only and refuses to run twice.
   * It imports employees, status history and daily totals. Screenshots stay in the old folder as an archive.
6. **Free tier:** the service sleeps after about 15 min without traffic, and the first request then takes about
   30–60 s. Clients ride it out with backoff, keep data locally and catch up afterwards. Upgrade the plan if that
   delay on the admin's first page load matters.

### Client build (PyInstaller)

1. Set `DEFAULT_SERVER_URL` in `client_app.py` to the service URL, for example
   `https://office-tracker-web.onrender.com`. It is the only embedded value: no keys and no passwords.
2. Build:
   ```bat
   venv\Scripts\activate
   pip install -r requirements-client.txt
   pyinstaller --noconfirm OfficeTrackerClient.spec
   ```
3. Distribute `dist\OfficeTrackerClient.exe`. A new laptop asks for the employee's name once. A laptop that ran V1
   reuses the name it saved and registers on its own (the old relay address and access key it saved are ignored).
   Either way, the laptop then appears on the **Devices** page as pending; approve it there.

## 9. Security summary

* **No secrets in source.**
  * The client embeds only the server URL.
  * Each device has its own revocable token, stored hashed.
  * Server secrets come from environment variables.
  * There is no default admin password: the first admin comes from env vars or `create_admin`.
* **Passwords and sessions:**
  * argon2id; the same timing whether or not the account exists.
  * Login is throttled per IP and per email.
  * Sessions are server-side and expire. Logout and password change really end them.
* **Requests:**
  * HTTPS: requests forwarded as `http` get a 308 redirect, plus HSTS.
  * CSRF: SameSite=Strict, plus a required `X-Requested-With` header on every state-changing admin call.
  * Browser hardening: strict CSP (no inline script), `X-Frame-Options: DENY`, `nosniff`.
  * CORS is off (same-origin).
* **Input:**
  * Every body is validated, and the overall body size is capped.
  * Images are checked in memory: real PNG/JPEG, size and dimensions.
* **Output:**
  * The website builds the DOM with `textContent`, so there is no HTML injection from names or reasons.
  * CSV cells are protected against formula injection.
* **Images:** Cloudinary `authenticated` assets, viewable only through URLs the server signs.
* **Identity:** employees are identified by device plus admin approval, not by name.
* **Privacy:**
  * There are no automatic screenshots.
  * Captures are refused while a privacy-excluded window is focused, and every request is shown in the employee's own
    client log.
  * Local screenshot copies are deleted after upload.

## 10. Cutover from V1

V1 and V2 can run side by side. Old laptops keep using the old relay and desktop admin until they get the new client.

1. Deploy V2 (section 8) and import the V1 data.
2. Roll out the new `OfficeTrackerClient.exe`. Approve each laptop and **link it to the imported employee** so their
   history continues.
3. When no laptop reports to the old relay any more, take V1 down:
   1. Stop and delete the old Render service and the desktop admin.
   2. Delete from the repo: `communication_server.py`, `admin_app.py`, `admin_receiver.py`, root `requirements.txt`,
      `OfficeTrackerAdmin.spec`, `OfficeTrackerReceiver.spec`, the old `build/` and `dist/` output, and
      `PROJECT_DOCUMENTATION.pdf`.
   3. Rotate the old shared access key (`OFFICE_TRACKER_CLIENT_TOKEN`), because it is baked into the V1 client exe.

## 11. Test checklist

An automated end-to-end suite has been run against a real MySQL 8.0 server and the real HTTP server, with Cloudinary
and screen capture faked (53 checks). Re-check in staging with real Cloudinary before go-live:

- [ ] **Health:** `GET /health` → `{"ok": true, "db": "ok", "cloudinary": true}`.
- [ ] **Login security:**
  - [ ] wrong password → 401;
  - [ ] 11th bad attempt within 5 min → 429;
  - [ ] the cookie is HttpOnly + Secure + SameSite=Strict;
  - [ ] a POST without `X-Requested-With` → 403;
  - [ ] after a password change, other browsers are logged out;
  - [ ] logout ends the session.
- [ ] **Enrollment:**
  - [ ] a new laptop shows "Waiting for admin approval";
  - [ ] it appears as pending on Devices;
  - [ ] after approval, its data recorded while pending appears.
- [ ] **Heartbeat:**
  - [ ] the dashboard shows the laptop Active/Idle within about 5 s;
  - [ ] it shows Offline about 30 s after closing the client;
  - [ ] a settings change (for example work hours) reaches the client within about 5 s.
- [ ] **Offline sync:**
  - [ ] disconnect the laptop's network, or let Render sleep, for a few minutes while changing activity;
  - [ ] reconnect: the history and totals for the gap appear, with no duplicates.
- [ ] **Capture end to end:**
  - [ ] Capture Now → Pending → Sent to laptop → Captured;
  - [ ] the thumbnail appears, full view and download work;
  - [ ] the image is in Cloudinary under `office-tracker/<id>-<name>/<date>/`;
  - [ ] the laptop's `upload_queue` folder is empty afterwards.
- [ ] **Private window:** focus WhatsApp, then Capture Now → "Skipped: private window", and no image is created.
- [ ] **Edge states:**
  - [ ] an offline employee → "Employee offline";
  - [ ] a second click while one is in progress → refused;
  - [ ] a stopped client → "Expired" after 60 s.
- [ ] **Reports:**
  - [ ] Today/Week/Month/Full history totals match the dashboard;
  - [ ] all three CSV downloads open in Excel;
  - [ ] a name starting with `=` is shown as text.
- [ ] **Retention:** with `SCREENSHOT_RETENTION_DAYS=0` on staging, Run cleanup now removes the images from
  Cloudinary and the gallery.
- [ ] **Revoke:** revoke a device → its client shows "revoked by the admin", and nothing more arrives.
