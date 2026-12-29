<p align="center">
  <a href="https://wanchurk-studio.com/"><img src="https://img.shields.io/badge/site-wanchurk--studio.com-176B56?style=for-the-badge" alt="Website: wanchurk-studio.com"></a>
  <a href="https://kjpuzi.com"><img src="https://img.shields.io/badge/partner-kjpuzi.com-ea580c?style=for-the-badge" alt="Partner: kjpuzi.com"></a>
</p>

<p align="center">
  <a href="https://wanchurk-studio.com/"><img src="static/img/wanchurk-studio-logo.png" width="96" height="96" alt="wanchurk-studio"></a>
</p>

<h1 align="center">wanchurk-studio</h1>

<p align="center">
  <a href="README.zh-CN.md">简体中文</a> · <a href="#supported-platforms">Supported Platforms</a> · <a href="https://wanchurk-studio.com/product/">Product tour</a> · <a href="https://wanchurk-studio.com/guide/">First-post guide</a>
</p>

Manage multiple social accounts in one open-source workspace. Customize posts for each account, request client approval, schedule on a shared calendar and check delivery by destination.

**Prefer not to host it yourself?** Use [wanchurk-studio.com](https://wanchurk-studio.com/). [Sign up](https://wanchurk-studio.com/accounts/signup/) or [sign in](https://wanchurk-studio.com/accounts/login/), then connect the social accounts you manage. No server or installation required.

**Want to self-host?** [Prepare your settings](#self-host), then choose [local Docker](#docker-setup) or [a production VPS](#vps-setup). You manage the server, integrations and backups.

| Feature | What you need to do when self-hosting |
| --- | --- |
| Social platform APIs | Register your own apps where required, request permissions, set callback URLs and credentials, then authorize each account. The hosted site’s credentials, approvals and API quotas do not transfer. |
| Studio REST API and MCP | Both run with the web app. Connect clients to your domain using authorization issued by your instance. No separate API server is needed. |
| Collecting payments | Skip this for internal use. To charge customers, integrate your own merchant account and handle payment notifications, refunds and access. The hosted site’s subscription billing system is not included. It does not collect payments for you. |

<a id="partners"></a>
**Partner:** [跨境铺子 · kjpuzi.com](https://kjpuzi.com) provides product sourcing, marketplace operations and tools for cross-border sellers.

[Installation](#self-host) · [APIs and payments](#connections) · [What’s new](#updates) · [API and MCP](#agents) · [License](LICENSE)

## Supported Platforms

✓ means Studio supports the feature. A dash means it is not integrated. Availability depends on account type, permissions and site settings.

| Platform | Publish | Comments | DMs | Insights |
|---|:---:|:---:|:---:|:---:|
| <img src="https://cdn.simpleicons.org/facebook" alt="" width="18" height="18" align="texttop">&nbsp;Facebook Pages | ✓ | ✓ | ✓ | ✓ |
| <img src="https://cdn.simpleicons.org/instagram" alt="" width="18" height="18" align="texttop">&nbsp;Instagram (Page-linked) | ✓ | ✓ | ✓ | ✓ |
| <img src="https://cdn.simpleicons.org/instagram" alt="" width="18" height="18" align="texttop">&nbsp;Instagram (Direct) | ✓ | ✓ | ✓ | ✓ |
| <img src="https://cdn.simpleicons.org/tiktok/181818/FFFFFF" alt="" width="18" height="18" align="texttop">&nbsp;TikTok | ✓ | — | — | ✓ |
| <img src="https://cdn.simpleicons.org/youtube" alt="" width="18" height="18" align="texttop">&nbsp;YouTube | ✓ | ✓ | — | ✓ |
| <img src="https://cdn.simpleicons.org/pinterest" alt="" width="18" height="18" align="texttop">&nbsp;Pinterest | ✓ | — | — | ✓ |
| <img src="https://cdn.simpleicons.org/threads/181818/FFFFFF" alt="" width="18" height="18" align="texttop">&nbsp;Threads | ✓ | ✓ | — | ✓ |
| <img src="https://cdn.simpleicons.org/bluesky" alt="" width="18" height="18" align="texttop">&nbsp;Bluesky | ✓ | — | — | — |
| <img src="https://api.iconify.design/logos/google-icon.svg" alt="" width="18" height="18" align="texttop">&nbsp;Google Business Profile | ✓ | — | — | ✓ |
| <img src="https://cdn.simpleicons.org/mastodon" alt="" width="18" height="18" align="texttop">&nbsp;Mastodon | ✓ | ✓ | — | — |
| <img src="https://cdn.simpleicons.org/devdotto/181818/FFFFFF" alt="" width="18" height="18" align="texttop">&nbsp;DEV.to | ✓ | — | — | — |
| <img src="https://cdn.simpleicons.org/x/181818/FFFFFF" alt="" width="18" height="18" align="texttop">&nbsp;X | ✓ | — | — | Opt-in |
| <img src="https://cdn.simpleicons.org/discord" alt="" width="18" height="18" align="texttop">&nbsp;Discord channels | ✓ | — | — | — |

**Comments** covers first comments or replies, not necessarily a full inbox. **Insights** covers account or post metrics.

- Connect an Instagram professional account through a Facebook Page or directly. TikTok requires creator choices before publishing a video. Connecting an account alone does not publish it.
- X and Discord are off by default. X starts with a single organization and has a separate sitewide trial switch. Manual metrics are independent. Discord posts only to the channel chosen during authorization.
- The optional commerce inbox is separate from the social inbox. A visible inbox does not mean a store is connected.

<a id="self-host"></a>
## Self-host Studio

### One-command setup · v0.2.0

For new installations only. Start Docker Engine 28+ with Linux containers, Compose 2.24+ and curl. You don’t need Git or a hand-written `.env`.

Linux / macOS (amd64 or arm64)

```sh
curl -qfsS --proto =https https://wanchurk-studio.com/install.sh | sh
```

Windows x64 · PowerShell 5.1 / 7

```powershell
& ([scriptblock]::Create((irm https://wanchurk-studio.com/install.ps1 -MaximumRedirection 0)))
```

Press Enter for a local instance or type the DNS hostname of your own server. The installer verifies the version, signing workflow, commit and image digest before running any Studio container. Open `/setup/` on **your instance** and use the private, single-use terminal code within 20 minutes. Name the site, create your administrator, and optionally store one developer app. This does not authorize a social account or configure payments.

These commands trust the official HTTPS download. You can also download and verify the script first. [v0.2.0](https://github.com/wanchurk/wanchurk-studio/releases/tag/v0.2.0) · [Installation, verification and recovery](selfhost/README.md)

### Manual installation from source

Install Git, Docker and a version of [Docker Compose](https://docs.docker.com/reference/compose-file/merge/) that supports `!override` and `!reset`. In a macOS or Linux terminal, complete step 1, then choose 2A or 2B. Keep development and production in separate directories. For upgrades, retain the existing `.env`, project name, volumes and encryption material.

### 1. Download the code and prepare private settings

```sh
git clone https://github.com/wanchurk/wanchurk-studio.git
cd wanchurk-studio
umask 077
printf '%s\n' '.git' '.env' '.env.*' 'media' 'backups' '*.sqlite3' >> .dockerignore
cp -n .env.example .env
```

Open `.env` in an editor. Generate separate random values for `SECRET_KEY`, `ENCRYPTION_KEY_SALT` and `DB_PASSWORD`. A password manager can generate long hexadecimal strings that also work in a database URL. Replace the example values. Back up the key and salt and keep them stable across upgrades. Keep `.env` out of Git and the image build context.

<a id="docker-setup"></a>
### 2A. Try it on your computer

Set `APP_URL` to `http://127.0.0.1:8000`. The development setup uses `DB_PASSWORD` to connect to the bundled PostgreSQL service. You can explore Studio without connecting social platforms or setting up payments.

Save the YAML below as `../studio.local.yaml`, one directory above the repository. It binds the web app to your computer and keeps the database port private. Run the commands from the repository root in the same terminal.

```yaml
services:
  app:
    ports: !override ["127.0.0.1:8000:8000"]
  postgres:
    ports: !reset []
```

```sh
dev() { docker compose -p studio-dev -f docker-compose.yml -f docker-compose.override.yml -f ../studio.local.yaml "$@"; }
dev config -q && dev up -d --build
dev ps -a
dev exec app python manage.py createsuperuser
curl -fsS http://127.0.0.1:8000/health/
```

Check that `migrate` exited successfully and that `app` and `worker` are running. Create the administrator when prompted, [sign in locally](http://127.0.0.1:8000/accounts/login/) and check the workspace and editor. For missing styles, inspect `dev logs tailwind` and run `dev exec tailwind npm run build` if needed. Keep this development setup off the public internet.

<a id="vps-setup"></a>
### 2B. Deploy to a VPS

1. Point a domain you control to the server. Replace `studio.example.com` everywhere below. The bundled Caddy proxy needs ports 80 and 443 for HTTPS. Already running a proxy? Read the [deployment checklist](DEPLOY-kjpuzi.md) before starting another one.
2. In `.env`, set `APP_DOMAIN=studio.example.com`, `APP_URL=https://studio.example.com`, `ALLOWED_HOSTS=studio.example.com` and `DEBUG=False`. Set `SIGNUP_MODE=invite` for invite-only registration or `SIGNUP_MODE=closed` for administrator-created accounts only. Configure your own email service for invitations and password resets.
3. For the bundled database, set `DATABASE_URL` to use host `postgres`, port `5432`, database `wanchurk`, user `postgres` and the same password as `DB_PASSWORD`. Follow the URL format in `.env.example` and keep the value private.
4. Save the YAML below as `../studio.edge.yaml`, one directory above the repository. This removes the default host ports for the web app and database. Run the commands from the repository root. **Stop if configuration or migration checks fail.**

```yaml
services:
  app:
    ports: !reset []
  postgres:
    ports: !reset []
```

```sh
prod() { docker compose -p studio-prod -f docker-compose.yml -f docker-compose.prod.yml -f ../studio.edge.yaml "$@"; }
prod config -q && prod up -d --build
prod ps -a
prod exec app python manage.py migrate --check
prod exec app python manage.py check --deploy
prod exec app python manage.py createsuperuser
curl -fsS https://studio.example.com/health/
```

Check that `migrate` exited with code 0 and that `app`, `worker`, `postgres` and `caddy` are running. Verify HTTPS, sign-in, styles and draft storage, then set up backups using the [deployment checklist](DEPLOY-kjpuzi.md). The `dev` and `prod` functions last only for the current shell. In a new terminal, return to the repository root and define the relevant function again.

<a id="connections"></a>
### 3. Connect APIs and payments as needed

- **Connect social accounts.** Expand the operator reference below and follow [Platform Credentials](#platform-credentials) for each channel. Register your own applications, use the exact HTTPS callbacks on your domain (not the hosted site) and supply credentials privately at runtime. Complete any required review, then have the account owner authorize access. Verify the selected account and permissions without publishing a test post.
- **Call your Studio instance.** Sign in and open `/organizations/api-keys/docs/`. Authorize your client with the minimum workspace permissions and check them with a read-only `GET /api/v1/me/`. For MCP, use `https://studio.example.com/api/v1/mcp` with your domain.
- **Charge customers.** Integrate your merchant account and build a checkout flow. A payment key alone cannot enable billing. Verify payment notifications, prevent duplicate access grants and update entitlements after refunds or cancellation. Test with the provider’s sandbox before collecting real payments.

---

![Publishing calendar showing scheduled posts and filters by account and status](.github/assets/studio-calendar.webp)

## About wanchurk-studio

Suppose your team is launching a product on Friday. The Instagram post needs a carousel, the Facebook post needs a link and the client wants to sign off before either goes out. Start with one draft, adjust the copy and media by account, then check the approval status and scheduled time in the calendar. If one destination needs attention, check its delivery record before retrying.

<a id="updates"></a>
## What’s new

- **X publishing:** Start with one organization or explicitly enable a sitewide trial. Each workspace needs its own authorization. Text-only posts do not require an attachment. The dedicated form also supports images and video.
- **Discord channels:** Choose a server channel through Discord, then send now or schedule a message. This optional connector does not read private conversations.
- **Sign-in and workspaces:** Signing in with Google is separate from connecting a YouTube channel. Existing accounts require an explicit link. Switch workspaces from your personal home and check expired connections before scheduling.
- **REST and MCP:** Inspect the permissions granted to your client before creating a draft. MCP clients can use OAuth with PKCE and resource discovery. See the [integration guide](#agents).
- **Prospect Desk shortcut:** A workspace can link to a separately operated lead tracker. The link is off by default and requires an explicit membership grant. The tracker, its data and its sign-in are not bundled with Studio.

## Features

| When you need to… | Where to start |
| --- | --- |
| Plan a campaign | Collect ideas on the board, reuse a post template and choose assets from the media library. |
| Adapt a draft | Select the destination accounts. Adjust captions, attachments and supported options for each, then compare previews. |
| Get sign-off | Route a draft through internal review or invite a client to approve it. Keep team notes out of the public caption. |
| Pick a time | Use the workspace time zone, calendar or a queue with recurring posting slots. Filter by account and status. |
| Handle replies | Assign supported comments, mentions, messages and reviews in the social inbox. Save a reply draft before sending. |
| Check results | Review delivery per destination. Compare post and account metrics for the selected date range. |

## Screenshots

| Post editor | Analytics |
| --- | --- |
| ![Choose an account, edit a caption and preview a draft](.github/assets/studio-post-editor.webp) | ![Channel performance over a selected date range](.github/assets/studio-analytics.webp) |

The screenshots illustrate the workflow. Available channels, reports and controls depend on your deployment and permissions.

<a id="agents"></a>
## Connect a client

The REST base is `/api/v1/` and the MCP endpoint is `/api/v1/mcp`. Start with a read-only scope check. Verify the workspace and permissions before you create, schedule or send anything. The [API and MCP reference](#integration-reference) lists the available operations.

[Contributing](CONTRIBUTING.md) · [Report a security issue privately](SECURITY.md) · [AGPL-3.0](LICENSE)

---

<details>
<summary><strong>Operator reference: installation, channel configuration, API and troubleshooting</strong></summary>

### Deploy from this repository

Import this repository in your hosting provider’s dashboard. Check the services and storage in its deployment manifest before going live.

```
https://github.com/wanchurk/wanchurk-studio
```

- **Heroku** — New → Create new app → Deployment method **GitHub** → pick the repo.
- **Render** — New → **Blueprint** → connect the repo.
- **Railway** — New project → **Deploy from GitHub repo** → pick the repo.

The repository must be public for a platform to fetch it on your behalf; otherwise connect your own GitHub account and select the repo. Manifests used on import: `Procfile` + `app.json` (Heroku), `render.yaml` (Render), `railway.toml` (Railway).

Review these settings before the first start. Each host supplies different defaults:

| Variable | Required | Description |
|----------|----------|-------------|
| `DJANGO_SETTINGS_MODULE` | Yes | Use `config.settings.production` in production. Verify the runtime setting. |
| `SECRET_KEY` | Yes | Generate a Django secret or verify that the host generated one. |
| `ENCRYPTION_KEY_SALT` | Yes | Generate and back up the encryption salt. Keep it stable on upgrades. |
| `DATABASE_URL` | Yes | Verify the PostgreSQL connection URL. Some hosting manifests supply it. |
| `ALLOWED_HOSTS` | Yes | Your app's domain, e.g. `studio.example.com` |
| `APP_URL` | Yes | Full public origin, e.g. `https://studio.example.com`. |
| `APP_DOMAIN` | Bundled Caddy | Hostname only, without a scheme or path. |
| `DB_PASSWORD` | Bundled PostgreSQL | Generate a private value that matches your database URL. |
| `STORAGE_BACKEND` | No | Set to `s3` for S3/R2 storage. Default: `local`. Heroku, Render, and Railway have ephemeral filesystems, so uploaded files are lost on redeploy without S3. |
| `SERVE_MEDIA` | No | Only used with `STORAGE_BACKEND=local`. Default: `true`, so Django serves uploads at `/media/`. Those files are served **unauthenticated** — anyone with the path can fetch them. That is required in this mode: Instagram, Threads, Facebook, Pinterest, Google Business and dev.to fetch attachment URLs server-side when publishing, so `/media/` must be publicly reachable. Only the media library, avatars and workspace icons are exposed this way (`PUBLIC_MEDIA_PREFIXES` in `config/urls.py`); comment attachments go through a permission-checked view. Set to `false` only when a reverse proxy or CDN serves those prefixes on the same public path instead. |
| `CADDY_MEDIA_ROOT` | No | docker-compose only. Where Caddy reads uploads from. Default: `/app/media`. Set to `/var/empty` when `STORAGE_BACKEND=s3` — the `media_data` volume survives the switch and Caddy cannot see `SERVE_MEDIA`, so it would otherwise keep serving whatever uploads were left behind. |
| `S3_ENDPOINT_URL` | If using S3 | S3-compatible endpoint URL |
| `S3_ACCESS_KEY_ID` | If using S3 | S3 access key |
| `S3_SECRET_ACCESS_KEY` | If using S3 | S3 secret key |
| `S3_BUCKET_NAME` | If using S3 | S3 bucket name |
| `EMAIL_HOST` | No | SMTP server for sending invitations and password resets |
| `EMAIL_PORT` | No | SMTP port (default: `587`) |
| `EMAIL_HOST_USER` | No | SMTP username |
| `EMAIL_HOST_PASSWORD` | No | SMTP password |
| `GOOGLE_AUTH_CLIENT_ID` | No | For Google OAuth login. Get from [Google Cloud Console](https://console.cloud.google.com/) → Credentials. |
| `GOOGLE_AUTH_CLIENT_SECRET` | No | Google OAuth secret |
| `CUSTOM_SIGNUP_URL` | No | Where "Sign up" links point, e.g. a waitlist or marketing page: the login page's link, the email sent when someone resets the password of an address with no account, and the redirect after an owner deletes their organization. Must be an `http(s)://` URL or a path starting with `/`. Default: the built-in `/accounts/signup/`. With `SIGNUP_MODE=open` that page stays open either way (so your page can link back to it); with `invite` or `closed`, everyone who may not sign up is redirected here instead (see [Restricting Sign-up](#signup-mode)). People with a pending invite are sent to the built-in signup, since only it accepts the invite (except with `closed`, where invites cannot create accounts). |
| `UNSPLASH_ACCESS_KEY` | No | Enables Unsplash stock-photo search in the composer. Create a free app at [unsplash.com/developers](https://unsplash.com/developers). |

For social media API keys, see [Platform Credentials](#platform-credentials). See `.env.example` for the basic settings.

### Dedicated publishing flows

X and Discord are off by default. Use your own application registrations with the callbacks `/social-accounts/callback/x/` and `/social-accounts/callback/discord/` on your instance. Both require HTTPS, database-backed sessions, an encryption salt, debug mode off and no configured Sentry DSN. Verify log redaction and publishing permissions before enabling either integration.

- X: Set `STUDIO_X_ENABLED` and a valid `STUDIO_X_ORGANIZATION_ID` for the original organization. Only `STUDIO_X_SITEWIDE=1` extends access to other organizations. Set it back to `0` to return to the original scope. Apply settings to both web and worker. Manual metrics require `STUDIO_X_METRICS_ENABLED`. For a reversible sitewide pause, seed the X connect-page visibility row once without overriding an existing choice and turn it off in the admin. This hides the connector and blocks new operations without deleting accounts or history. In sitewide mode, a credit rejection (HTTP 402) also hides X until an administrator restores it. Check the shared balance and outstanding schedules before resuming.
- Discord: `STUDIO_DISCORD_ENABLED` is an instance-wide setting, not an organization allowlist. Members still need permission and must choose a channel in Discord.
- Google sign-in authenticates the Studio user. It does not grant access to a YouTube channel.
- Prospect Desk: keep `STUDIO_PROSPECT_DESK_ENABLED` off until a separate HTTPS origin and individual grants have been approved. Configure the origin and grants privately. Revoking the Studio link does not end a session in the separate application.

### Optional: Commerce Messages

The manual shop inbox is off by default. To enable it, set `COMMERCE_INBOX_ENABLED=true` in the web service's runtime environment (the deployment `.env` for Docker Compose). Keep `DJANGO_SETTINGS_MODULE=config.settings.production` and redeploy or recreate the web service with the updated code and environment. Do not use the local preview settings on a server.

After signing in, open a workspace and choose **Commerce Messages** (电商消息) in the sidebar, or visit `/commerce/` to return to the current workspace's inbox. Members need `use_inbox` to see conversations and `reply_from_inbox` as well to record or edit them. This inbox stores manually entered conversations, drafts and status changes; it does not sync messages from shops or send replies to buyers.

To turn it off, set `COMMERCE_INBOX_ENABLED=false` and recreate the web service. The sidebar entry disappears and its URLs return 404. Existing records and the social inbox are unchanged.

## Fully Local Development (without Docker)

Run everything natively - no Docker, no PostgreSQL install. Uses SQLite for the database.

### Prerequisites

- Python 3.12+
- Node.js 20+

### Setup

**1. Clone and configure**

```bash
git clone https://github.com/wanchurk/wanchurk-studio.git
cd wanchurk-studio
cp .env.example .env
```

**2. Switch to SQLite**

Open `.env` and replace the `DATABASE_URL` line:

```
DATABASE_URL=sqlite:///db.sqlite3
```

That's it - no database server to install or manage.

**3. Set up Python**

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

**4. Set up Tailwind CSS**

```bash
cd theme/static_src
npm install
cd ../..
```

**5. Run database migrations**

```bash
python manage.py migrate
```

**6. Create your admin account**

```bash
python manage.py createsuperuser
```

**7. Start the app (3 terminal tabs)**

Tab 1 - Tailwind watcher:
```bash
cd theme/static_src && npm run start
```

Tab 2 - Django dev server:
```bash
source .venv/bin/activate
python manage.py runserver
```

Tab 3 - Background worker:
```bash
source .venv/bin/activate
python manage.py run_studio_worker
```

Open http://localhost:8000 and log in with the superuser you created.

### Daily workflow (Docker-free)

```bash
source .venv/bin/activate                # activate Python env
python manage.py runserver               # start web server
# (open another tab)
python manage.py run_studio_worker           # start worker
```

> **Note:** SQLite is fine for local development and small deployments. For production or heavy concurrent usage, switch to PostgreSQL.

## Running Tests

```bash
pytest
```

With coverage:

```bash
pytest --cov=apps --cov-report=term-missing
```

## Linting & Type Checking

```bash
ruff check .                             # lint
ruff format --check .                    # format check
mypy apps/ config/ --ignore-missing-imports  # type check
```

Auto-fix lint issues:

```bash
ruff check --fix .
ruff format .
```

## Production Deployment

### VPS installation and upgrades

For a new installation, follow the [VPS steps](#vps-setup). Before upgrading, back up PostgreSQL and the media volume, review the migration plan and retain a rollback version. Reuse the original project name, override files and secrets. With the `prod` function above, run `prod config -q`, then `prod up -d --build` only after review. Check `prod ps -a` and `prod exec app python manage.py migrate --check`. Never recreate production with the development settings.

With the default `STORAGE_BACKEND=local`, Caddy serves uploaded media directly from the `media_data` volume at `/media/`, so large images and video never occupy a Gunicorn worker thread and byte-range requests (video seeking) work. Django's own `/media/` route stays available as the fallback for deployments without this proxy.

### Other Platforms

| Platform | Config file | Notes |
|----------|-------------|-------|
| **Heroku** | `Procfile` + `app.json` | Check the release migration, web and worker process types. Use a setup that keeps the worker running. |
| **Railway** | `railway.toml` | Verify that the web service, a separate worker and PostgreSQL are provisioned. Run migrations before serving traffic. Importing the repository alone does not verify these steps. |
| **Render** | `render.yaml` | Review the Blueprint for web, worker and PostgreSQL settings and check costs before deploying. |

All platforms with ephemeral filesystems require `STORAGE_BACKEND=s3` - see `.env.example` for S3 configuration.

**Memory sizing.** Importing the app costs roughly 100 MB before it serves a request, and a warmed Gunicorn worker settles near 200 MB - so the shipped command runs a single threaded worker (`--workers 1 --threads 4`), which fits a 512 MB dyno with room for media handling. Raise `--workers` only when you raise the memory to match; a rule of thumb is 250 MB per worker. Do **not** add `--max-requests`: gthread stops heartbeating at the start of the request that trips the counter, so the arbiter kills the worker mid-request once `--timeout` (30s) passes - which drops whichever upload happened to be that request, and uploads here can be up to 1 GB. The `worker` process needs the same headroom: it downloads videos to disk and streams them to the platform, and if it is killed mid-publish (Heroku's R15, an OOM kill, a deploy) the affected post is failed by the confirmation sweep rather than left in limbo.

**One worker, reserved publishing capacity.** `run_studio_worker` runs one process with two task execution threads: one for publishing and publish confirmation, and one for inbox sync, analytics, health checks, media, and maintenance. It claims jobs only when their thread is available and keeps the existing database locks, retries, and repeating schedules. Task logs include dispatch delay and execution duration. The default dispatcher poll interval is one second (`--sleep`). With the shipped publisher and web concurrency limits, peak database demand is 17 connections, below the 20-connection PostgreSQL limit.

**Why Heroku uses `--duration 3600`.** Peak allocations can raise RSS permanently because CPython and glibc retain freed pages. Hourly recycling stops admitting general work first, while publishing continues until that job finishes; the publishing thread then drains and the process exits cleanly. SIGINT/SIGTERM stop admission on both threads and let in-flight work finish, subject to the platform's shutdown grace period. Unfinished jobs retain their locks for normal recovery. Don't go below ~1800s, where Heroku's crash cool-off starts to engage. Docker, Render, and Railway use the command without a duration, so they do not depend on a clean-exit restart policy. The legacy `python manage.py process_tasks` command remains available for rollback.

**`MALLOC_ARENA_MAX`.** glibc gives each thread its own arena (up to 64 MB) capped at `8 x nproc`, and containers report the host's core count, so the cap is effectively unbounded. This app has real thread churn - the publisher builds a fresh pool every 15s and boto3's managed transfer adds ten threads per download - and those arenas are never returned to the OS. On Heroku this is already set to 2 by the repo's `.profile`, which applies to web, worker, the release phase and one-off `heroku run` dynos alike; it is written as a default rather than an override, so a config var still wins if you want to tune it. Deploy targets that build from the `Dockerfile` (Render, Railway, docker-compose) do not read `.profile` - set it in their own environment config if the host is memory-tight.

See the [architecture notes](development_specs/architecture.md) for more detail.

<a id="signup-mode"></a>
### Restricting Sign-up

Local evaluation does not require a public server. For OAuth callbacks and webhooks, provide a reachable HTTPS endpoint as required by each platform. Registration is open by default. Use `SIGNUP_MODE` to restrict it:

| Value | Who may create an account |
|---|---|
| `open` (default) | Anyone. |
| `invite` | Only visitors who followed a valid invitation link. |
| `closed` | Nobody. Create accounts in the Django admin. Invitations can only be sent to people who already have an account. |

```bash
SIGNUP_MODE=invite
```

Applies to both the email form and social logins — guarding only the form
would leave the provider callback open, since `SOCIALACCOUNT_AUTO_SIGNUP`
creates the account there without ever rendering the signup page.

**Signing in is never affected**, including for users who authenticate
through Google: an existing account is connected by email rather than
signed up.

In `invite` mode the invitation must be unaccepted and unexpired, so a
single link cannot be reused indefinitely. Invitations are sent from
**Settings → Members**.

What a visitor who may not sign up sees depends on `CUSTOM_SIGNUP_URL`:

- **Empty:** a "Sign-up is closed" page, and the login page hides its
  "Sign up" link.
- **Set** (e.g. `https://example.com/signup`): they are redirected there —
  from `/accounts/signup/` and from the Google callback alike, before any
  account is created — and the login page's "Sign up" link points there too.
  In `invite` mode, visitors with a valid invitation still get the built-in
  signup. Studio refuses to start if the URL points back at its own
  `/accounts/signup/`, which would loop.

Things to expect with a redirect: a new Google user goes through Google's
consent screen before being redirected; someone whose Google email differs
from the email of their existing account counts as new; and an invitee who
opens the link in one browser and signs up in another has no invitation
there.

An unrecognised value stops the app at startup rather than falling back to
a default — a typo that silently leaves sign-up open is the failure worth
being loud about.

## Project Structure

```
wanchurk-studio/
├── config/
│   ├── settings/
│   │   ├── base.py            # Shared settings
│   │   ├── development.py     # Local dev overrides
│   │   ├── production.py      # Production hardening
│   │   └── test.py            # Test overrides
│   ├── urls.py                # Root URL configuration
│   ├── wsgi.py
│   └── asgi.py
├── apps/
│   ├── accounts/              # Custom User model, auth, OAuth, sessions
│   ├── organizations/         # Organization management
│   ├── workspaces/            # Workspace CRUD
│   ├── members/               # RBAC, invitations, middleware, decorators
│   ├── settings_manager/      # Configurable defaults with cascade logic
│   ├── credentials/           # Platform API credential storage (encrypted)
│   └── common/                # Shared: encrypted fields, scoped model managers
├── providers/                 # Social platform API modules (one file per platform)
├── templates/                 # Django templates
│   ├── base.html              # Layout with sidebar + nav
│   └── components/            # Reusable HTMX partials
├── static/
│   └── js/                    # Vendored HTMX + Alpine.js
├── theme/                     # django-tailwind theme app
│   └── static_src/
│       ├── src/styles.css     # Tailwind directives
│       └── tailwind.config.js
├── Dockerfile
├── docker-compose.yml         # Dev: app + worker + postgres
├── docker-compose.prod.yml    # Prod override: adds Caddy, uses Gunicorn
├── Caddyfile                  # Reverse proxy + auto-HTTPS config
├── .env.example               # All environment variables
├── Procfile                   # Heroku
├── app.json                   # Heroku app manifest
├── railway.toml               # Railway config
└── render.yaml                # Render blueprint
```

> **Settings selection:** The `DJANGO_SETTINGS_MODULE` environment variable controls which settings file Django uses. The defaults are already wired for each context: `manage.py` uses `development`, `wsgi.py`/`asgi.py` use `production`, and `pytest` uses `test` (via `pyproject.toml`). Docker Compose files and platform deploy configs (Heroku, Render) also set it explicitly. You only need to override it manually if you want a non-default module for a specific command, e.g. `DJANGO_SETTINGS_MODULE=config.settings.production python manage.py check --deploy`.

## Platform Credentials

The blocks below list variable names only. Set private values in your deployment environment, never in the repository.

To connect social media accounts, you need API credentials from each platform's developer portal. You can set these via environment variables in `.env` (see `.env.example`) or, per organization, through the Django admin at `{APP_URL}/admin/` → **Credentials → Platform credentials** (superuser only). If a platform is configured in both places, the `.env` value takes precedence.

**Admin UI access (superuser only):** The Django admin at `{APP_URL}/admin/` (for example `https://app.example.com/admin/`) is restricted to superuser accounts — only a superuser can view or edit platform credentials there. If you don't already have one, create a superuser, then sign in and open **Credentials → Platform credentials**:

```bash
python manage.py createsuperuser
# Docker: use dev for the local stack above or prod for production
# dev exec app python manage.py createsuperuser
```

**Redirect URI:** When registering your app on any platform, set the OAuth redirect URI to:

```
{APP_URL}/social-accounts/callback/{platform}/
```

For example, if your `APP_URL` is `https://app.example.com`, the Facebook redirect URI would be `https://app.example.com/social-accounts/callback/facebook/`.

> **TikTok:** use the slug `social1` instead of `tiktok` — TikTok rejects redirect URIs containing their brand name. See the [TikTok](#tiktok) section.

<a id="meta-connect"></a>
### Meta (Facebook, Instagram, Threads)

Facebook and Instagram share the same Meta app credentials. Threads runs on the same Meta app but uses a **separate app identity** — its own App ID, App Secret, and redirect URI list (steps 6-7 below).

1. Go to [Meta for Developers](https://developers.facebook.com/) and create a new app (type: **Business**)
2. Under **App Settings → Basic**, copy your **App ID** and **App Secret** — the plain ones, for Facebook and Instagram. Once the Threads use case is added this page also lists a **Threads App ID** / **Threads App Secret**; those are a different app identity and belong in the Threads variables in step 7, not here.
3. In the App Dashboard, go to **Use cases** and add the following four use cases. For each use case, click into it and go to **Permissions and features** to add the required optional permissions:

   **Use case: "Manage everything on your Page"** (Facebook)
   - This use case auto-includes `business_management`, `pages_show_list`, and `public_profile`
   - Add these optional permissions: `pages_manage_posts`, `pages_manage_engagement`, `pages_read_engagement`, `pages_read_user_content`, `pages_manage_metadata`, `read_insights`

   **Use case: "Messenger from Meta"** (Facebook Messaging)
   - Required to enable the `pages_messaging` permission, which is not available under the "Manage Pages" use case
   - Add the optional permission: `pages_messaging`

   **Use case: "Manage messaging & content on Instagram"** (Instagram)
   - Add these permissions: `instagram_basic`, `instagram_content_publish`, `instagram_manage_comments`, `instagram_manage_insights`, `instagram_manage_messages`, `pages_manage_metadata`

   **Use case: "Access the Threads API"** (Threads)
   - This use case auto-includes `threads_basic`
   - Add these optional permissions: `threads_content_publish`, `threads_manage_insights`, `threads_manage_replies`

4. Under **Facebook Login → Settings → Valid OAuth Redirect URIs**, add the following redirect URIs:
   ```
   {APP_URL}/social-accounts/callback/facebook/
   {APP_URL}/social-accounts/callback/instagram/
   ```
   > **Threads is separate.** Its callback does **not** belong here — the Threads use case keeps its own redirect URI list. See step 7.
5. **Webhooks (required for the inbox).** In the App Dashboard, go to **Webhooks** (also reachable via **Use cases → Manage everything on your Page → Webhooks**) and subscribe to the **Page** object:
   - **Callback URL:** `{APP_URL}/webhooks/facebook/`
   - **Verify token:** the value of `FACEBOOK_WEBHOOK_VERIFY_TOKEN` from your `.env` (any random string; generate one and set the env var before clicking *Verify and save*)
   - After verification, subscribe to the `feed`, `mention`, and `messages` fields. `feed` is what carries comments on your Page's posts.

   > **This step is easy to miss and fails silently.** Connecting a Page subscribes it to your app automatically, so the account shows as healthy either way — but without the callback URL configured here, Meta never delivers anything. Comments then arrive only through the 5-minute polling fallback, and mentions not at all. Run `python manage.py diagnose_facebook --account-id <uuid>` to check.

   **If you connect Instagram through this Facebook app, also subscribe to the `Instagram` object** on the same Webhooks page:
   - **Callback URL:** `{APP_URL}/webhooks/facebook/` (the same endpoint — it handles both platforms)
   - Subscribe to the `comments`, `mentions`, and `messages` fields.

   > `comments` and `mentions` belong to the **Instagram** object, not the Page — a Page accepts only its own fields (`feed`, `mention`, `messages`, …). Studio subscribes the Instagram *account* automatically on connect, but the object-level configuration here can only be done in the dashboard. Without it, Instagram comments arrive only via the 5-minute poll and mentions not at all.
6. Set the environment variables:
   ```
   PLATFORM_FACEBOOK_APP_ID
   PLATFORM_FACEBOOK_APP_SECRET
   # Optional: Facebook Login for Business configuration ID for agency/multi-business onboarding
   PLATFORM_FACEBOOK_CONFIG_ID
   FACEBOOK_WEBHOOK_VERIFY_TOKEN
   ```
   When `PLATFORM_FACEBOOK_CONFIG_ID` is set, Facebook and the Facebook-login
   Instagram connector use that Login for Business configuration instead of
   sending an ad-hoc `scope` list. Configure the required permissions and asset
   selection in Meta's configuration, and include every business whose Pages
   should be available to the login.
   Include `instagram_manage_messages` and `pages_manage_metadata` in that
   configuration too; changing the code's scope list does not change Meta's configuration.
7. **Threads:** the "Access the Threads API" use case gets its own App ID, App Secret, and redirect URIs. Go to **Use cases → Access the Threads API → Settings** and add the Threads redirect URI:
   ```
   {APP_URL}/social-accounts/callback/threads/
   ```
   Then copy the **Threads App ID** and **Threads App Secret** (also listed under **App settings → Basic**, alongside — and different from — your Facebook App ID) and set:
   ```
   PLATFORM_THREADS_APP_ID
   PLATFORM_THREADS_APP_SECRET
   ```
   These have no fallback: until both are set, Threads shows as **Not Configured** on the connect page. Sending the Facebook App ID to Threads fails with error `4476002`.

### Instagram DMs and reply windows

Both Instagram connectors receive DMs and supported incoming media in the unified
inbox and send text replies. The Facebook Login connector uses the selected
Page's token and ID for conversations and sending, while incoming webhook entries
identify the Instagram account. Studio adds `messages` to that Page's existing
subscription without replacing Facebook feed/mention fields.

For Facebook Login Instagram messaging, the login needs `instagram_manage_messages`
and `pages_manage_metadata`, a linked professional account, and the Page's
`MESSAGING` task. In Instagram, enable **Settings → Messages and story replies →
Message controls → Connected tools → Allow access to messages**. Reconnect existing
accounts after adding permissions, including permissions in any Login for Business
configuration. Missing DM permissions do not disable publishing or comment polling.

Self-hosted installations must configure the required permissions and access
levels on their own Meta apps.

When `PLATFORM_FACEBOOK_CONFIG_ID` is set, Facebook Login for Business gets its
permissions from Meta's configuration rather than the OAuth scope list. Include
`instagram_manage_messages` and `pages_manage_metadata` in that configuration;
changing the code's scope list does not change Meta's configuration.

For external customers, complete Meta App Review, the required Advanced Access,
and business verification. Prepare a review recording showing login and account
selection, a customer DM appearing in Studio, an incoming attachment, a text reply,
and receipt of that reply in Instagram. Configure the Instagram object's `messages`
field and callback in the Meta dashboard; the Page subscription alone does not
configure the app-level callback.

REST/MCP sends use the 24-hour window measured from the customer's latest verified
message to that account. They may save drafts after that window closes. A person
can review and send from the web inbox for up to seven days only after Meta approves
**Human Agent** access and an administrator enables the matching app setting:

- `PLATFORM_FACEBOOK_HUMAN_AGENT_ENABLED=true` for Facebook Messenger and Instagram via Facebook Login.
- `PLATFORM_INSTAGRAM_HUMAN_AGENT_ENABLED=true` for Instagram Direct.
- For organization credentials, set `human_agent_enabled` to `true` on the applicable platform's credential JSON.

These settings default to false. Do not enable them before approval. No endpoint
or MCP argument can declare a programmatic reply human-operated. After seven days,
or when the message timestamp cannot be verified, wait for a new customer message.

After deployment, apply migrations and check each affected connection:

```sh
python manage.py migrate
python manage.py diagnose_instagram_messages --account-id <uuid> --refresh-scopes
python manage.py subscribe_webhooks --platform instagram --retry-failed
```

The diagnostic command does not send DMs; `--refresh-scopes` saves the verified
permission result. Reconnect any account with missing grants before retrying its
subscription. Live verification should cover text and media reception, a text
reply within 24 hours, duplicate/echo suppression, and an approved human support
reply after 24 hours. Incoming media URLs may expire; open Instagram if an
attachment cannot load. Outgoing media and new automated reply workflows are not
included.

### Instagram (Direct, via Instagram Login)

The Instagram (Direct) connector uses the **Instagram API with Instagram Login** - a separate OAuth flow from the Facebook Login-based Instagram connector above. It works with **Professional** Instagram accounts (Business or Creator) **without** requiring a linked Facebook Page.

> **Account-type requirement:** Personal Instagram accounts have no API access since the Instagram Basic Display API was retired on 2024-12-04. Users must convert their account to Professional first (free, in IG Settings → *Account type and tools* → *Switch to professional account*).

1. In the same Meta app, go to **Use cases** and add the **"Instagram API"** use case
2. Under **API setup with Instagram Login**, note your **Instagram App ID** and **Instagram App Secret** (these are different from your Facebook App ID/Secret)
3. Go to **Permissions and features** and add the required permissions:
   - `instagram_business_basic`, `instagram_business_content_publish`, `instagram_business_manage_comments`, `instagram_business_manage_messages`, `instagram_business_manage_insights`
4. Under **API setup with Instagram Login → Step 4: Set up Instagram business login**, click **Set up** and add the redirect URI (must match exactly, including the trailing slash):
   ```
   {APP_URL}/social-accounts/callback/instagram_login/
   ```
5. Under **API setup with Instagram Login → Step 3: Configure webhooks**, set:
   - **Callback URL:** `{APP_URL}/webhooks/instagram_login/`
   - **Verify token:** the value of `INSTAGRAM_LOGIN_WEBHOOK_VERIFY_TOKEN` from your `.env` (any random string; generate one and set the env var before clicking Verify and save). After verification, subscribe to the `messages`, `comments`, and `mentions` fields.
6. Set the environment variables:
   ```
   PLATFORM_INSTAGRAM_APP_ID
   PLATFORM_INSTAGRAM_APP_SECRET
   INSTAGRAM_LOGIN_WEBHOOK_VERIFY_TOKEN
   ```

### TikTok

1. Go to the [TikTok Developer Portal](https://developers.tiktok.com/) and create a new app
2. Add the products **Login Kit** and **Content Posting API**
3. Configure the redirect URI — use `social1`, not `tiktok` (TikTok rejects URIs containing their brand name):
   ```
   {APP_URL}/social-accounts/callback/social1/
   ```
4. Required scopes: `user.info.basic`, `video.publish`, `video.upload`, `video.list`
5. Note: TikTok uses **Client Key** (not Client ID). Copy the **Client Key** and **Client Secret** from your app dashboard
6. Set the environment variables:
   ```
   PLATFORM_TIKTOK_CLIENT_KEY
   PLATFORM_TIKTOK_CLIENT_SECRET
   ```
7. For production review, record the demo video against a TikTok **Sandbox** showing every requested scope in use.

### Google (YouTube, Google Business Profile)

YouTube and Google Business Profile can share the deployment’s Google Cloud credentials. Google website sign-in is separate.

- First connection, reconnection and workspace invitations require consent before redirecting to Google. Publishing and comments use `youtube.force-ssl`; channel analytics additionally requests `youtube.readonly` and `yt-analytics.readonly`. The upload grant is not requested twice. A partial grant cannot replace a connection.
- Create YouTube drafts through the API, then use the web composer to confirm the channel, title, description, visibility, audience and upload notice. Reopen older drafts and queued items to confirm those choices. Changed material and copies require a new review.
- Before a public reply, display `youtube_video_title`, `youtube_uploader`, the full comment body and `youtube_reply_as`. Check `reply_eligibility.can_send` on the original top-level comment. Sentiment is unavailable. An unconfirmed delivery is not proof of failure: check the original thread before retrying.

YouTube analytics uses native channel reports: views, total watch time, average
percentage viewed, likes, comments, shares and subscribers gained. The 7/30/90-day
windows follow Pacific calendar dates and end yesterday. Missing reports remain
unavailable; daily chart gaps are not reconstructed from lifetime totals. YouTube
engagement rates are not calculated. Headline averages come from the whole-period
report rather than averages of daily percentages.

Existing YouTube connections keep their grants and do not require a migration
reconnect. New connections and voluntary renewals record the user who authorized
them. Disconnecting YouTube, deleting that recorded authorizing user, or requesting
organization deletion immediately removes YouTube connections and copied API data,
including comment and publish-error notification copies. Original authored posts
and uploaded media remain; other organization data keeps its 14-day deletion grace
period. Cancelling organization deletion requires reconnecting YouTube.

The daily YouTube compliance worker checks authorization and retained video
existence in every connection status, including videos older than 90 days. Copied
profiles/comments are refreshed by day 25 and removed by day 29 if retrieval still
fails. Authorized statistical history is retained for 180 days; current lifetime
statistics also require verified authorization and video existence. Revocation is
attempted after local cleanup commits; transient failures use an encrypted outbox
that expires after seven days.

Automatic age-based enforcement defaults to off until staging counts and worker
execution have been reviewed (`YOUTUBE_COMPLIANCE_ENFORCEMENT=false`). Explicit
deletion requests and confirmed permanent grant rejection still trigger immediate
cleanup. See [the YouTube audit implementation and rollout notes](development_specs/youtube-audit-remediation.md)
before enabling enforcement. Intelligence is outside this remediation.

1. Go to the [Google Cloud Console](https://console.cloud.google.com/) and create a new project (or select an existing one)
2. Enable the following APIs under **APIs & Services → Library**:
   - **YouTube Data API v3** (for YouTube)
   - **YouTube Analytics API** (for native YouTube channel reports)
   - **My Business Account Management API**, **My Business Business Information API**, and **Google My Business API** (for Google Business Profile)
3. Go to **APIs & Services → Credentials** and create an **OAuth 2.0 Client ID** (type: Web application)
4. Add the following redirect URIs under **Authorized redirect URIs**:
   ```
   {APP_URL}/social-accounts/callback/youtube/
   {APP_URL}/social-accounts/callback/google_business/
   ```
5. Copy the **Client ID** and **Client Secret**
6. Required scopes:
   - **YouTube:** `https://www.googleapis.com/auth/youtube.upload`, `https://www.googleapis.com/auth/youtube.readonly`, `https://www.googleapis.com/auth/youtube.force-ssl`, `https://www.googleapis.com/auth/yt-analytics.readonly`
   - **Google Business Profile:** `https://www.googleapis.com/auth/business.manage`
7. Set the environment variables:
   ```
   PLATFORM_GOOGLE_CLIENT_ID
   PLATFORM_GOOGLE_CLIENT_SECRET
   ```

### Pinterest

1. Go to the [Pinterest Developer Portal](https://developers.pinterest.com/) and create a new app
2. Under your app settings, add the redirect URI:
   ```
   {APP_URL}/social-accounts/callback/pinterest/
   ```
3. Copy the **App ID** and **App Secret**
4. Required scopes: `user_accounts:read`, `boards:read`, `boards:write`, `pins:read`, `pins:write`
5. Set the environment variables:
   ```
   PLATFORM_PINTEREST_APP_ID
   PLATFORM_PINTEREST_APP_SECRET
   ```

### Bluesky

No developer app registration needed. Users connect by entering their Bluesky handle and an **App Password**:

1. Log in to [Bluesky](https://bsky.app/)
2. Go to **Settings → Privacy and Security → App Passwords**
3. Create a new app password and use it when connecting your account in wanchurk-studio

### Mastodon

No developer app registration needed. wanchurk-studio automatically registers an OAuth application on each Mastodon instance when a user connects their account. Users just need to enter their instance URL (e.g., `mastodon.social`).

### DEV.to

No developer app registration needed. Users connect by entering a personal **API key**:

1. Log in to [DEV.to](https://dev.to/) and open **[Settings → Extensions](https://dev.to/settings/extensions)**
2. Under **DEV Community API Keys**, enter a description (e.g. `wanchurk-studio`) and click **Generate API Key**
3. Copy the generated key and paste it when connecting your account in wanchurk-studio

Posts publish as DEV.to articles (title + Markdown body). The key can be revoked at any time from the same settings page.

## Inbox: Backfill Historical Messages

See [Supported Platforms](#supported-platforms) for an overview. Inbox access is specific to each platform and permission grant.

To import historical messages (e.g., from the last 7 days):

```bash
python manage.py backfill_inbox --days 7
```

Options:
- `--days N` - Number of days to backfill (default: 7)
- `--platform NAME` - Only backfill a specific platform (e.g., `facebook`, `youtube`, `tiktok`)
- `--account-id UUID` - Only backfill a specific account

For Facebook this recovers comments on the Page's posts from the last 30 days — useful after fixing a webhook that was never delivering, since comments missed while it was broken are otherwise invisible:

```bash
python manage.py backfill_inbox --platform facebook --days 30
```

## Inbox: Diagnosing a Facebook Page That Receives Nothing

When a Page's comments never reach the inbox, or a post's first comment never appears, the cause is usually a permission that was not granted or a webhook that was never configured — neither of which is visible from inside the app. Ask Meta directly:

```bash
python manage.py diagnose_facebook --account-id <uuid>
```

It reports the token's granted scopes (a missing `pages_manage_engagement` is why first comments fail), which app is subscribed to the Page and to which fields (`feed` is what carries comments), and whether comments are readable at all. Add `--subscribe` to repair a missing Page subscription in place, or `--json` for output to paste into an incident.

<a id="integration-reference"></a>
## API & MCP for Agents

wanchurk-studio ships a REST API and an MCP (Model Context Protocol) server so agents and scripts can read analytics, manage media, and create or schedule posts. Both share the same authentication, permission model, rate limits, and audit log. Pick whichever protocol fits your client.

**Base URL:** `{APP_URL}/api/v1/` (e.g. `https://studio.example.com/api/v1/`)

### Authentication

Grant only the workspace permissions the client needs. Prefer OAuth where supported. For API keys, use the client’s secret store and an HTTPS authorization header. Never put credentials in a URL, shell history or version control. Check the caller and workspace permissions with `GET /api/v1/me/`.

Permission keys: `create_posts`, `publish_directly`, `upload_media`, `view_analytics`, `use_inbox`, `reply_from_inbox`. Each endpoint requires the relevant permission; missing permissions return `403`.

### Rate Limits

| Scope | Limit |
|---|---|
| Per-key writes | 120 / min |
| Per-key reads | 300 / min |
| Per-workspace aggregate | 1000 / min |
| Per-key calls, all kinds | 1,000 / hour |
| Per-key calls, all kinds | 20,000 / day |

The hourly and daily caps count REST and MCP calls together (every JSON-RPC message, including `ping` and `tools/list`), over fixed UTC hours and UTC days. Calls refused with `429` don't count against them. Rate-limit responses (`429`) include a `tier` (`per_key_hourly`, `per_key_daily`, …) and `Retry-After`, `X-RateLimit-Limit`, and `X-RateLimit-Remaining` headers; for the hourly and daily caps `Retry-After` is the time until the window resets.

Don't poll faster than the data changes. Studio syncs the inbox every 5 minutes and analytics every hour, so `GET /inbox/` more often than every 5 minutes, or analytics more often than hourly, returns the same data and spends your budget.

### REST Endpoints

| Method | Path | Purpose | Permission |
|---|---|---|---|
| `GET` | `/me` | Inspect caller scope and workspace permissions | — |
| `GET` | `/accounts` | List connected social accounts | — |
| `POST` | `/posts` | Create a draft or scheduled post | `create_posts` (+ `publish_directly` to schedule) |
| `GET` | `/posts/{post_id}` | Read a single post | — |
| `PATCH` | `/posts/{post_id}` | Update draft fields | `create_posts` |
| `POST` | `/posts/{post_id}/schedule` | Schedule a draft | `create_posts` + `publish_directly` |
| `POST` | `/posts/{post_id}/cancel` | Revert a scheduled post to draft | `create_posts` |
| `GET` | `/analytics/accounts/{account_id}` | Channel analytics summary (7/30/90-day window) | `view_analytics` |
| `GET` | `/analytics/posts/{post_id}` | Post analytics with per-platform metrics | `view_analytics` |
| `POST` | `/media` | Upload a media file (multipart) | `upload_media` |
| `GET` | `/media/{media_id}` | Retrieve a media asset | — |
| `GET` | `/media` | List media assets (filter, paginate) | — |
| `GET` | `/inbox` | List inbox messages (filter by status/type/account, paginate) | `use_inbox` |
| `GET` | `/inbox/{message_id}` | Read one inbox message with its reply thread | `use_inbox` |
| `POST` | `/inbox/{message_id}/replies` | Draft a reply (set `send: true` to deliver it now) | `use_inbox` (+ `reply_from_inbox` to send) |
| `PATCH` | `/inbox/replies/{reply_id}` | Edit a draft reply | `use_inbox` |
| `POST` | `/inbox/replies/{reply_id}/send` | Deliver a draft reply to the platform | `reply_from_inbox` |
| `DELETE` | `/inbox/replies/{reply_id}` | Discard a draft reply | `use_inbox` |
| `POST` | `/mcp` | JSON-RPC 2.0 endpoint for MCP clients | — |

Post creation, media uploads, and inbox reply creation accept `idempotency_key` (or `Idempotency-Key` header) for safe retries.

For inbox reply creation, reuse the same key and request to replay the original response without creating or sending another reply. A failed create-and-send response is replayed too; retrieve the retained failed reply from the message thread and retry delivery via `/inbox/replies/{reply_id}/send`.

### MCP Tools

The MCP server lives at `POST {APP_URL}/api/v1/mcp` and speaks JSON-RPC 2.0 over Streamable HTTP. It implements the standard `initialize`, `tools/list`, `tools/call`, and `ping` methods. Tools:

| Tool | Purpose | Permission |
|---|---|---|
| `list_accounts` | List social accounts this API key can act on | — |
| `create_draft` | Create a draft post (caption, title, media, first comment, optional proposed publish time) | `create_posts` |
| `schedule_post` | Create and schedule a post in one step | `create_posts` + `publish_directly` |
| `schedule_draft` | Schedule an existing draft | `create_posts` + `publish_directly` |
| `get_post` | Retrieve a post with aggregate status and per-platform state | — |
| `list_posts` | List posts newest-first, with optional status filter and cursor pagination | — |
| `cancel_post` | Revert a scheduled post back to draft | `create_posts` |
| `search_media` | Find media assets by query, type, tags, or folder | — |
| `get_media` | Retrieve a single media asset by ID | — |
| `upload_media` | Upload a small base64-encoded file (≤ 1 MB raw). For larger files, use REST `POST /media`. | `upload_media` |
| `get_account_analytics` | Channel analytics over a rolling 7–90 day window | `view_analytics` |
| `get_post_analytics` | Per-platform metrics for a single post (safe for polling drafts) | `view_analytics` |
| `list_inbox_messages` | List inbox items (comments, mentions, DMs, reviews) with their reply threads | `use_inbox` |
| `get_inbox_message` | Retrieve one inbox message and its reply thread | `use_inbox` |
| `create_reply_draft` | Draft a reply to an inbox message (saved, not sent) | `use_inbox` |
| `update_reply_draft` | Replace the body of a draft (or failed) reply | `use_inbox` |
| `discard_reply_draft` | Delete a draft (or failed) reply | `use_inbox` |
| `send_reply` | Deliver a reply (`reply_id`, or `message_id` + `body` to draft-and-send) | `reply_from_inbox` |

### Connecting an MCP client

Add `{APP_URL}/api/v1/mcp` to an OAuth-capable client. Review the site, workspace and requested permissions in the browser before granting access. Clients can use discovery and PKCE. Start with `tools/list` and a read-only call. Saving a reply draft is distinct from sending it.

## Tech Stack

| Layer | Technology |
|-------|-----------|
| Backend | Django 5.x |
| Frontend | Django templates, HTMX, Alpine.js |
| CSS | Tailwind CSS 4 via django-tailwind |
| Database | PostgreSQL 16+ |
| Background jobs | django-background-tasks (no Redis required) |
| Auth | django-allauth (email + Google OAuth) |
| Media | Pillow (images), FFmpeg (video) |
| Deployment | Docker, Gunicorn, Caddy |

---

## Troubleshooting

The `dev` commands below refer to the [local stack](#docker-setup). For the VPS setup above, use `prod` instead.

**Docker: `postgres` container is unhealthy**
Wait 10-15 seconds after `dev up -d` for the health check to pass, then retry your command. Check logs with `dev logs postgres`.

**`python manage.py migrate` fails with connection errors**
Make sure PostgreSQL is running and healthy. For Docker: `dev ps` should show postgres as "healthy". For local: verify the `DATABASE_URL` in `.env` matches your setup.

**Tailwind CSS changes not appearing**
Make sure the Tailwind watcher is running: `cd theme/static_src && npm run start`. If styles still don't update, try `npm run build` for a full rebuild.

**OAuth callback errors ("redirect URI mismatch")**
The redirect URI registered on the platform must exactly match `{APP_URL}/social-accounts/callback/{platform}/`. Check that `APP_URL` in `.env` matches the URL you're accessing (including `http` vs `https` and port number).

**Threads: "No app ID was provided in the request" (error `4476002`)**
Threads uses its own App ID, not the Facebook one. Set `PLATFORM_THREADS_APP_ID` / `PLATFORM_THREADS_APP_SECRET` from **Use cases → Access the Threads API → Settings**, and register `{APP_URL}/social-accounts/callback/threads/` in that same panel — the Facebook Login redirect URI list does not cover Threads. See the [Meta](#meta-connect) section.

**Background tasks not running (posts not publishing)**
Make sure the worker is running: `python manage.py run_studio_worker`. In Docker: check `dev logs worker`.

**A post is stuck on "Publishing"**
It shouldn't stay there. `confirm_pending_publishes` runs every 60s and settles anything in that status: asynchronous publishes (TikTok accepts the upload, then transcodes) are confirmed against the platform and marked published or failed with the platform's own reason, and a post whose worker died mid-publish is failed after `PUBLISHER_STALE_PUBLISHING_TIMEOUT` so it becomes editable and retryable again. It is never re-published automatically - we can't tell "the platform never saw it" from "the platform took it and we crashed before recording that", and a duplicate video on a live account can't be undone. A third case is kept distinct on purpose: when the platform accepted the upload but we can't reach it to ask what happened, the sweep keeps reconciling for `PUBLISHER_UNCONFIRMED_TIMEOUT` (6h by default) and, if it never learns the answer, fails the post with copy that tells the user to **check the account before republishing** rather than to try again - the post may already be live. If posts sit on "Publishing" for longer than that, the worker isn't running (see above) or is being killed repeatedly - check its memory.

**Uploaded images 404 in production (and Instagram/Facebook/Pinterest posts fail)**
With `STORAGE_BACKEND=local`, `/media/` must be publicly reachable. Check that `SERVE_MEDIA` is not set to `false` unless your reverse proxy serves `MEDIA_ROOT` at that same path, and that `MEDIA_ROOT` is on a persistent volume. Those platforms fetch attachment URLs server-side, so a 404 there fails the publish, not just the thumbnail.

</details>

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup, coding guidelines, and how to submit pull requests.

## Security

To report a security vulnerability, see [SECURITY.md](SECURITY.md). Do not open a public issue.

## License

[AGPL-3.0](LICENSE) - see LICENSE for details.
