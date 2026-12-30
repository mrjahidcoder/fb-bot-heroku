# FB Bot (Heroku)

[![Deploy to Heroku](https://www.herokucdn.com/deploy/button.svg)](https://heroku.com/deploy?template=https://github.com/mrjahidcoder/fb-bot-heroku)

Simple Web Dashboard to manage your Facebook account & Pages (React, Comment, Join Group, Create Post) on Heroku or locally.

---

## Deploy on Heroku (1-Click)

1. Click the **Deploy to Heroku** button above.
2. Enter an **App name** and set **`LOGIN_PASSWORD`** (your dashboard password).
   - *(Optional)* Set **`PROXY_URL`** (`http://user:pass@host:port`) to reduce Facebook checkpoints on cloud IPs.
3. Click **Deploy app** and wait for the build to finish.
4. Open your app URL and sign in with `LOGIN_PASSWORD`.
5. Click **Cookies**, paste your Facebook cookies (exported from the **Cookie-Editor** extension), then click **Check login** and **Refresh pages**.

> Cookies and Pages are saved encrypted in Heroku Postgres automatically, so your login stays saved after restarts.

---

## What You Can Do

- **React & Change React:** Like, Love, Care, Haha, Wow, Sad, or Angry across selected Pages (running again with a different reaction switches it automatically).
- **Comment Queue:** Paste multiple comments separated by commas or new lines — posts one per Page safely and removes each comment live once posted.
- **Join Group:** Send join requests to Facebook groups sequentially with safe delays.
- **Create Post:** Post text, links, and photos (1-to-1 order, random, or album) to **My Wall / Pages** or **Joined Groups**, with live auto-remove for posted items.
- **Safe by Default:** **Select all** selects Pages only and keeps **Main Profile** unchecked to protect your main ID.

---

## Heroku Settings (Optional)

| Variable | Description |
| --- | --- |
| `LOGIN_PASSWORD` | **Required.** Password to open the web dashboard. |
| `PROXY_URL` | Optional HTTP/SOCKS5 proxy (`http://user:pass@host:port`). |
| `CHROME_JS_MAX_MB` | `256` for Basic (512 MB) dyno, `384`+ for Standard-2X (1 GB) dyno. |
| `TZ` | Timezone for logs (default: `Asia/Dhaka`). |

---

## Run Locally (Optional)

Open **PowerShell** and run:

```powershell
git clone https://github.com/mrjahidcoder/fb-bot-heroku.git
cd fb-bot-heroku
python -m venv venv
Set-ExecutionPolicy RemoteSigned
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m playwright install chromium
python fb_ui.py --open
```

*(On Windows you can also double-click `start_ui.bat`.)*
