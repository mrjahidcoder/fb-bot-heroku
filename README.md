# FB Studio — Facebook Account & Page Automation (Local & Heroku)

[![Deploy to Heroku](https://www.herokucdn.com/deploy/button.svg)](https://heroku.com/deploy?template=https://github.com/mrjahidcoder/fb-studio-heroku)

Lightweight, low-RAM **Playwright (Chromium)** automation dashboard and CLI for managing a Facebook account and Pages that you own. Runs seamlessly on **Heroku Container Stack** (with password login + Fernet-encrypted PostgreSQL session persistence) as well as locally on Windows, Linux, or macOS.

---

## Features

- **React & Smart Reaction Changing:** React (`Like`, `Love`, `Care`, `Haha`, `Wow`, `Sad`, `Angry`) across multiple Pages with controlled concurrency and staggered launches. Re-running on an already-reacted post with a different reaction automatically switches to the new reaction (same reaction is skipped cleanly).
- **Comments Queue with Live Auto-Remove:** Paste comma- or line-separated comments (`Nice, Good, Valo, ...`). The first `N` comments post for `N` selected Pages one-by-one with safe cooldown delays, and each comment removes itself live from the queue the moment it succeeds (unsent or failed comments remain intact). Includes **Split mode** (`Comma / Line` or `Line only`) and an **Auto emojis** toggle.
- **Join Group Mode:** Send join requests (or join public groups) from any selected Pages/accounts sequentially with safe delays, auto-handling rules checkboxes and detecting pending/already-joined states.
- **Create Post Mode (Own Wall / Pages & Joined Groups):**
  - Publish to **My Wall / Selected Pages** or **Joined Groups** with text, links (auto link preview), images, or any combination.
  - Supports **comma/line status queues** with live auto-removal.
  - Upload up to **100 photos** with **1-to-1 Order** (`Status #1 ↔ Photo #1`), **Random 1/post**, or **All together** (up to 10-photo album) modes — paired/random photos auto-remove live when posted.
  - Automatically converts `.webp`, `.avif`, `.bmp`, and `.jfif` images to clean JPEG for Facebook compatibility.
  - Handles both 1-step (Profile/Group) and 2-step (`Next` → `Post` on Facebook Pages) composers.
- **Account Safety Built-In:**
  - Pure real Playwright browser sessions (no raw GraphQL burst mode).
  - **Select all** selects all Pages while keeping **Main Profile (`@main`) unchecked** by default to protect your main ID (you can still check Main Profile manually whenever needed).
  - Automatic retries (`action_retries: 3`) with confirmation checks, plus immediate batch halt (`STOP:`) if Facebook shows a checkpoint or temporary rate limit.
  - Clickable **View screenshot** links right in the live log whenever a failure screenshot is captured.
- **Heroku-Ready Cloud Mode:**
  - `LOGIN_PASSWORD` dashboard authentication with `HttpOnly` HMAC-signed cookies and brute-force throttling.
  - Encrypted Heroku PostgreSQL persistence (`heroku-postgresql:essential-0` + Fernet via `SESSION_SECRET`) so cookies, cached Pages, and daily stats survive dyno restarts.
  - Low-RAM Chromium tuning (`max_parallel_contexts=1`, `--disable-dev-shm-usage`, `--renderer-process-limit=1`, configurable V8 heap limit) and optional `PROXY_URL` support.

---

## Deploy to Heroku

### Option A — One-Click Deploy
Click the **Deploy to Heroku** button at the top of this page, set `LOGIN_PASSWORD` (and optionally `PROXY_URL`), and deploy.

### Option B — Heroku CLI (Container Stack)
```bash
git clone https://github.com/mrjahidcoder/fb-studio-heroku.git
cd fb-studio-heroku

heroku create your-fb-studio-app
heroku stack:set container -a your-fb-studio-app
heroku addons:create heroku-postgresql:essential-0 -a your-fb-studio-app
heroku config:set \
  LOGIN_PASSWORD="your-strong-password" \
  SESSION_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" \
  -a your-fb-studio-app

# Optional (recommended on cloud IPs to avoid Facebook checkpoints):
# heroku config:set PROXY_URL="http://user:pass@host:port" -a your-fb-studio-app

git push heroku main
```

Open your Heroku app URL, sign in with `LOGIN_PASSWORD`, paste your Facebook cookies (`Cookie-Editor` JSON or raw `c_user=...; xs=...`), click **Check login** and **Refresh pages** — everything syncs encrypted to PostgreSQL automatically.

### Environment Variables

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `LOGIN_PASSWORD` | Yes (Heroku) | *(unset)* | Password to unlock the Web UI (leave unset for passwordless local `127.0.0.1` mode). |
| `SESSION_SECRET` | Auto on Heroku | *(unset)* | Secret key for Fernet-encrypting cookies & Page cache in PostgreSQL and signing login cookies. |
| `DATABASE_URL` | Auto on Heroku | *(unset)* | Attached automatically by `heroku-postgresql:essential-0`. |
| `PROXY_URL` | Optional | *(unset)* | HTTP or SOCKS5 proxy (`http://user:pass@host:port` or `socks5://...`) passed to Playwright Chromium. |
| `CHROME_JS_MAX_MB` | Optional | `256` | V8 JS heap limit per renderer in MB (`256` on Basic 512 MB dyno; `384+` on Standard-2X 1 GB). |
| `CHROME_RENDERER_LIMIT` | Optional | `1` | Max Chromium renderer processes in low-RAM container mode. |
| `FB_MAX_PARALLEL` | Optional | `1` (Heroku) / `2` (local) | Override max concurrent browser contexts for react-only batches. |
| `TZ` | Optional | `Asia/Dhaka` | Timezone for logs and daily counts. |

> **Tip on Heroku Dyno Size & IPs:** `Basic` (512 MB) works for light text/react tasks with `max_parallel_contexts=1`; **`Standard-2X` (1 GB)** is recommended for heavy photo uploads. Because Heroku uses AWS datacenter IPs, setting a residential `PROXY_URL` helps minimize Facebook login checkpoints.

---

## Local Setup (Windows / Linux / macOS)

```bash
git clone https://github.com/mrjahidcoder/fb-studio-heroku.git
cd fb-studio-heroku
pip install -r requirements.txt
python -m playwright install chromium
```

1. Keep your Facebook account language set to **English (US)**.
2. Start the local Web UI (on Windows you can also double-click `start_ui.bat`):
   ```bash
   python fb_ui.py --open
   ```
3. Open `http://127.0.0.1:8800`, click **Cookies**, paste JSON exported from **Cookie-Editor** (or save `cookies.json` following `cookies.example.json`), then click **Check login** and **Refresh pages**.

---

## CLI Usage

```bash
python fb.py check
python fb.py profiles                                                    # discover & cache Pages
python fb.py --as "Page One" react "POST_URL" --type love                # like/love/care/haha/wow/sad/angry
python fb.py --as "Page One" comment "POST_URL" "Great post!"
python fb.py --as "Page One" comment "POST_URL" --comments-file list.json
python fb.py --as "Page One" post "POST_URL" --react love --comment "Nice!"
python fb.py --as "Page One" join "GROUP_URL"
python fb.py --as "@main" publish --text "Hello!" --image photo.jpg      # post to own wall/Page
python fb.py --as "Page One" publish "GROUP_URL" --text "Hi!" --link "https://example.com" --image p1.jpg
python fb.py --as "Page One" add "PROFILE_URL"
python fb.py --as "Page One" message "PROFILE_URL" "Hello"
```

Global flags go **before** the subcommand: `--fast`, `--show`, `--no-anti-spam`, `--ask`, `--as "NAME"`, `--as-file targets.json`, `--server`, `--port`.

---

## Configuration (`config.json`)

| Key | Default | Description |
| --- | --- | --- |
| `headless` | `true` | Run Chromium headless (`--show` overrides locally). |
| `delay_min` / `delay_max` | `8` / `25` | Delay range (seconds) between multiple URLs. |
| `max_parallel_contexts` | `2` (`1` on Heroku) | Max concurrent contexts for react-only batches (comments, joins, and posts always run `1` at a time). |
| `profile_delay` | `[3, 7]` | Stagger delay (seconds) between starting profiles for reacts. |
| `comment_delay` | `[12, 25]` | Safe cooldown (seconds) between profiles when commenting. |
| `join_delay` | `[8, 16]` | Safe cooldown (seconds) between profiles when joining groups. |
| `post_delay` | `[15, 30]` | Safe cooldown (seconds) between profiles when publishing posts. |
| `typing_delay_ms` | `[65, 165]` | Per-character human typing delay range (ms). |
| `action_retries` | `3` | Max attempts per action before failing. |
| `anti_spam` | `true` | Spintax & random emoji variation for comments (`--no-anti-spam` or UI toggle disables). |

---

## Safety & Privacy

- `cookies.json`, `cookies_backup.json`, `profiles.json`, `state.json`, `actions.log`, `screenshots/`, and `.post_media/` are all excluded in `.gitignore` and `.dockerignore` — never commit session data to Git.
- Use only on Facebook accounts and Pages that you own and manage.
