<div align="center">

# 🎧 KuKuFM Downloader Bot

**A Telegram bot that searches KuKuFM / Kuku TV stories and downloads them as Audio or Video – with a rich story card, premium emojis, coloured buttons, subscriptions, pause & resume and a full admin panel.**

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/YOUR_GITHUB_USERNAME/YOUR_REPO_NAME)
&nbsp;
[![Deploy to Heroku](https://www.herokucdn.com/deploy/button.svg)](https://www.heroku.com/deploy?template=https://github.com/YOUR_GITHUB_USERNAME/YOUR_REPO_NAME)

> ⚠️ **Before you click a button:** upload this project to **your own GitHub repository** and replace
> `YOUR_GITHUB_USERNAME/YOUR_REPO_NAME` in the two links above with your real repository
> (e.g. `https://github.com/john/kukufm-bot`). Both buttons read `render.yaml` / `app.json` from that repo.

</div>

---

## 📑 Table of contents

1. [Features](#-features)
2. [Commands for premium / normal users](#-commands-for-premium--normal-users)
3. [Admin commands](#-admin-commands)
4. [Owner commands](#-owner-only-commands)
5. [How to use the bot (step by step)](#-how-to-use-the-bot-step-by-step)
6. [Environment variables](#-environment-variables)
7. [Where do I get the values?](#-where-do-i-get-the-values)
8. [Deploy on Render](#-deploy-on-render)
9. [Deploy on Heroku](#-deploy-on-heroku)
10. [Run with Docker / VPS / locally](#-run-with-docker--vps--locally)
11. [Python version, build & start commands](#-python-version-build--start-commands)
12. [Keeping the KuKuFM token fresh](#-keeping-the-kukufm-token-fresh)
13. [Troubleshooting](#-troubleshooting)
14. [Project structure](#-project-structure)

---

## ✨ Features

### Downloading
- 🔗 **Paste a link** (`kukufm.com`, `links.kukufm.com`, `kukutv.com`, `links.kukutv.app` …) and the story card appears – no `/start` needed.
- 🔎 **Type a story name or any keyword** and the bot searches it directly – no `/search` and no `/start` needed (just like pasting a link).
- 🎵 **Audio mode** (m4a / mp3) and 🎬 **Video mode** (mp4).
- 📥 Download **all episodes**, or choose a range: `1-10`, `5`, `1,3,7`, `all`.
- 🔁 Smart cache: an episode that was already uploaded is re-sent instantly from Telegram instead of downloading again.
- 🛠 `/fix` re-downloads and replaces broken cached episodes.
- ❌ **Instant cancel** – `/cancel` or the **Cancel** button stops the running episode *immediately* (ffmpeg is killed, a running upload is aborted, nothing more is sent).
- ⏸ **Pause & Resume** – pause any download, keep as many paused stories as you like, and continue each one later exactly where you stopped (see below).

### Story card (Telegram Rich Message)
- Cover image, **`English title | Local-language title`** (for example `The Sea King's Bride | கடல் ராஜாவின் மணமகள்`).
- Native table: **Author · Language · Genres (English only) · Episodes · Plays · Rating · Mode**.
  - **Plays** is shown like `261M`, **Rating** like `4.7 (52,751)`; if KuKuFM has no data the card shows `N/A`.
- Premium (custom) emojis in the title, in the table rows and on every coloured button.
- Coloured buttons: *All Episodes, Select Episodes, Audio / Video mode, Cover, Artist, Save this Story, Back*.

### Pause & Resume
- The **⏸ Pause** button sits next to **❌ Cancel** on the download progress message.
- Tap it while a story is downloading → the download stops at once and the story is **saved** (no limit on how many stories a user can pause – also for admins and the owner).
- Pausing the same story again only **updates** its saved entry – no duplicates.
- `/resume` lists **all** your paused stories as buttons. Tap one → the story card opens (Audio / Video, Cover, Artist, **Remove from Resume List**) and the download continues from the next unfinished episode.
- Finished episodes disappear from the list automatically; a completed story is removed completely.

### Force Subscribe (all users)
- Every user – **free and premium** – must join **all required channels** before the bot works. The check runs on every message and button tap and **again right before every download**.
- Personal single-use invite links (valid 24 h) are shown as coloured buttons plus a **🔄 TRY AGAIN** button.
- If a user **leaves** a required channel, the bot sends him a **DM immediately** with a fresh join button (a periodic sweep is the backup).
- The owner can add as many channels as he likes: `/addfsub`, `/delfsub`, `/forcesub on|off`.
- `/approval <user_id>` (admin + owner) → that user **does not have to join** the channels (`/unapproval <user_id>` removes it).
- The bot must be an **admin** in every required channel (with *Invite Users*).

### Download summary
When a download finishes the bot sends the summary as the **last message** (after all episodes): requested / completed / failed, download time, upload time, total time and who it was completed for (username, or the profile name).

### Users, plans and security
- 💎 Premium subscriptions per language scope (`all`, `tamil`, `hindi` …), free **trial**, authorised users, admins and an owner.
- 🛡 Users without access are blocked automatically (except `/start` and `/id`).
- 🆔 `/id` shows any user their Telegram ID (tap to copy).
- 🔄 Typing any other command **automatically cancels** the story / question that was open, so numbers are never mixed up with an old prompt.

### Customisation
- Custom `/start` message, photo and buttons for *normal* and *premium* users (`/cmk`).
- Per-user audio metadata: artist, thumbnail, caption, save image (`/metadata`).
- Saved stories list (`/saved_stories`).
- Shortcuts (reusable text templates).

### Token tools (Owner)
- `/set_kuku_referral_token` reads the token **instantly**: user id, real expiry date (IST) and time left come from the token itself. A token without an expiry (a test word) gets a friendly joke instead of fake numbers.
- A **new token replaces the old one everywhere** (database, MongoDB, environment, running downloads) – the old token is never used again.
- `/remindexpiry` shows the token status, and the bot **messages the owner automatically 24 hours before the token expires**.

### Hosting friendly
- Flask keep-alive web server (works on Render / Heroku free web services).
- Optional **MongoDB** so settings, subscriptions, saved & paused stories survive restarts and redeploys.
- ffmpeg is bundled through `imageio-ffmpeg` if the server has none.

---

## 👤 Commands for premium / normal users

| Command | What it does |
|---|---|
| `/start` | Opens the main menu. |
| *(paste a story link)* | Opens the story card. |
| *(type a name / keyword)* | Searches stories directly. |
| `/search <text>` or `/s <text>` | Search stories. Without text the bot asks for the keyword (with a **🏠 Home** button). |
| `/dl <link or slug>` | Open / download a story by link or slug. |
| `/lang` (`/language`, `/lang <code\|all>`) | Choose the language filter (all, tamil, hindi, english, malayalam, telugu, kannada, bengali, marathi, gujarati). |
| `/fix <range>` | Re-download & replace cached episodes, e.g. `/fix 1-5` or `/fix all`. |
| `/cancel` | Cancel the open question **or** stop the running download immediately. |
| `/resume` | Show all paused stories and continue one. |
| `/mysub` | Your plan, remaining days and scope. |
| `/trial` (`/trialinfo`) | Free trial status. |
| `/saved_stories` (`/saves`) | Your saved stories. |
| `/metadata` | Audio metadata panel (artist, thumbnail, caption). |
| `/set_artist <name>` (`/setartist`) / `/remove_artist` | Set / reset the audio artist tag. |
| `/set_thumb` (send or reply to a photo) / `/remove_thumb` | Set / remove the audio thumbnail. |
| `/set_caption <text>` / `/remove_caption` | Set / reset the caption template. |
| `/set_save` (send or reply to a photo) | Custom image for saved stories. |
| `/id` | Shows your Telegram user ID (works for everybody). |
| `/whoami` | Your account, ID, role and plan – works for **free users too** (shows *Free Plan*). |
| `/help` | Usage guide. |

---

## 🛡 Admin commands

Admins can use everything above plus:

| Command | What it does |
|---|---|
| `/admin` | Admin dashboard (buttons for the actions below). |
| `/addpremium <user_id> <days> [scope]` (`/addsub`) | Give a premium subscription (`scope` = `all` or a language). |
| `/removesub <user_id> [days]` | Remove a subscription, or deduct days. |
| `/subinfo <user_id>` | Subscription details of a user. |
| `/subs` | List all active subscriptions. |
| `/trial <user_id> <minutes>` | Give a temporary trial. |
| `/settrial <episodes> <hours>` | Free-trial limits. |
| `/resettrial <user_id>` | Reset a user's trial. |
| `/setpremium <text>` | Text shown on the premium plan screen. |
| `/cmk` (`/custom_message_keyboard`) | Custom `/start` buttons: colours, layout, icons. |
| `/preset_premium_6` (`/setprem6`) | Apply the 6-button premium start preset. |
| `/setstartnormal <text>` / `/setstartpremium <text>` | `/start` text for normal / premium users. |
| `/setphotonormal` / `/setphotopremium` | `/start` photo (send or reply to a photo). |
| `/addbtn [normal\|premium] <green\|blue\|red> <Text> \| <URL or /command>` | Add a `/start` button. |
| `/clearbtn [normal\|premium\|all]` | Remove custom buttons / photos. |
| `/shortcut`, `/setshortcut <name> <text>`, `/delshortcut <name>` | Manage text shortcuts. |
| `/approval <user_id>` (or reply to the user) | Exempt a user (free or premium) from joining the required channels. |
| `/unapproval <user_id>` | Remove that approval. |
| `/set_kuku_referral_token <token>` | Set a new KuKuFM refresh token. |
| `/view_kuku_fm_referral_token` | Show the active token. |

---

## 👑 Owner-only commands

| Command | What it does |
|---|---|
| `/stats` | Bot statistics and configuration. |
| `/users` | List authorised users. |
| `/adduser <id>` / `/removeuser <id>` | Authorise / remove a user ID. |
| `/addadmin <id>` / `/removeadmin <id>` | Promote / demote an admin. |
| `/admins` | List owner and admins. |
| `/broadcast <message>` | Send a message to all users. |
| `/forcesub [on\|off]` | Show / switch Force Subscribe and list the required channels. |
| `/addfsub <chat_id> <title> [link]` | Add a required channel (bot must be admin there). |
| `/delfsub <chat_id>` | Remove a required channel. |
| `/remindexpiry` | **Token status** (token, expiry in IST, time left). The bot also DMs you automatically 24 hours before expiry. |

---

## 🚀 How to use the bot (step by step)

1. Send **`/start`** (optional – you can also paste a link or type a name straight away).
2. **Open a story** – paste its KuKuFM link, or type its name (e.g. `Alpha Devathai`) and tap a result.
3. On the card choose **🎵 Audio** or **🎬 Video**, and turn **Cover / Artist** on or off.
4. Tap **📥 All Episodes**, or **🔢 Select Episodes** and send a range like `1-10`.
5. Episodes arrive one by one. Use **⏸ Pause** to save your progress or **❌ Cancel** to stop immediately.
6. Later, send **`/resume`**, tap the story and it continues from the next episode.
7. Tap **💾 Save this Story** to keep it in `/saved_stories`.

---

## 🔐 Environment variables

| Variable | Required | Default | Description |
|---|:---:|---|---|
| `BOT_TOKEN` | ✅ | – | Bot token from [@BotFather](https://t.me/BotFather). |
| `API_ID` | ✅ | – | Telegram API ID (my.telegram.org). |
| `API_HASH` | ✅ | – | Telegram API hash. |
| `OWNER_ID` | ✅ | – | Your numeric Telegram ID (send `/id` to the bot). |
| `KUKU_REFRESH_TOKEN` | ✅ | – | KuKuFM refresh token of an account that can play the stories. Can be changed later with `/set_kuku_referral_token`. |
| `AUTH_USERS` | – | empty | Comma separated user IDs that may always use the bot. |
| `KUKU_LANG` | – | `all` | Default language filter. |
| `MONGO_URL` | – | empty | MongoDB URI. Strongly recommended on Render / Heroku so data survives redeploys. |
| `MONGO_DB_NAME` | – | `kukufm_bot` | MongoDB database name. |
| `AUDIO_FORMAT` | – | `m4a` | `m4a` or `mp3`. |
| `AUDIO_BITRATE` | – | `192k` | Used for mp3. |
| `MAX_CONCURRENT_DOWNLOADS` | – | `5` | Parallel downloads. |
| `UPLOAD_CHUNK_SIZE` | – | `1048576` | Upload chunk size in bytes. |
| `TIME_OFFSET_SECONDS` | – | `auto` | Clock offset fix for Telegram time errors. |
| `FORCE_SUB_ENABLED` | – | `True` | Master switch for Force Subscribe (also `/forcesub on\|off`). |
| `FORCE_SUB_CHANNELS` | – | 2 default channels | JSON list `[{"title":"..","link":"..","chat_id":"-100.."}]` used until the owner edits the list with `/addfsub`. |
| `FORCE_SUB_EXEMPT_OWNER` | – | `True` | The owner never has to join. |
| `FORCE_SUB_SWEEP_SECONDS` | – | `60` | Backup "who left?" check interval (0 = off). |
| `PORT` | – | `8080` | Keep-alive web server port (Render / Heroku set it automatically). |
| `LOG_LEVEL` | – | `INFO` | Log level. |
| `DOWNLOAD_DIR`, `TEMP_DIR` | – | auto | Working folders. |

---

## 🧭 Where do I get the values?

- **BOT_TOKEN** – open [@BotFather](https://t.me/BotFather) → `/newbot`.
- **API_ID / API_HASH** – log in at <https://my.telegram.org> → *API development tools*.
- **OWNER_ID** – send `/id` to the bot after it runs once, or ask [@userinfobot](https://t.me/userinfobot).
- **KUKU_REFRESH_TOKEN** – the refresh token of your logged-in KuKuFM account (it is a long JWT text).
- **MONGO_URL** – create a free cluster on <https://www.mongodb.com/atlas> → *Connect* → *Drivers* → copy the `mongodb+srv://…` URI.

---

## 🟣 Deploy on Render

### One click
1. Upload this project to your GitHub (see the note at the top) and fix the Render button link.
2. Click **Deploy to Render**, sign in, and fill in the environment variables.
3. Press **Apply** – Render builds the `Dockerfile` and starts the bot.

### Manual (step by step)
1. Render Dashboard → **New +** → **Web Service** → connect your GitHub repository.
2. **Runtime / Language:** `Docker` (recommended – installs ffmpeg for you).
   - *Without Docker:* choose `Python 3`, then
     **Build Command:** `pip install -r requirements.txt`
     **Start Command:** `python bot.py`
     and add the environment variable `PYTHON_VERSION` = `3.12.1`.
3. **Instance type:** Free works; a paid instance keeps the bot awake.
4. Add the [environment variables](#-environment-variables).
5. Click **Create Web Service**.
6. **Free plan only:** the service sleeps without traffic – create a free monitor on <https://uptimerobot.com> that opens `https://YOUR-SERVICE.onrender.com/health` every 5 minutes.

---

## 🟪 Deploy on Heroku

### One click
1. Upload this project to your GitHub and fix the Heroku button link.
2. Click **Deploy to Heroku**, fill in the config vars, then **Deploy app**.
3. Open **Resources** and switch the `worker` dyno **on** (container deploys run the bot as a `worker`).

### Manual (step by step, container stack)
```bash
heroku login
heroku create your-app-name
heroku stack:set container -a your-app-name

heroku config:set BOT_TOKEN=xxxx API_ID=123456 API_HASH=xxxx OWNER_ID=123456789 \
                  KUKU_REFRESH_TOKEN=xxxx MONGO_URL="mongodb+srv://..." -a your-app-name

git push heroku main
heroku ps:scale worker=1 -a your-app-name
heroku logs --tail -a your-app-name
```
`heroku.yml` already tells Heroku to build the `Dockerfile` (ffmpeg included) and to run the bot as the `worker` process.

### Without Docker (buildpacks)
```bash
heroku stack:set heroku-24 -a your-app-name
heroku buildpacks:add --index 1 heroku-community/apt -a your-app-name   # reads Aptfile (ffmpeg)
heroku buildpacks:add heroku/python -a your-app-name                    # reads runtime.txt (python-3.12.1)
```
The `Procfile` starts the bot with `web: python bot.py` (buildpack deploys use the `web` dyno: `heroku ps:scale web=1`).

> ℹ️ Heroku's disk is temporary and wiped on every restart – set `MONGO_URL` so your data stays.

---

## 🐳 Run with Docker / VPS / locally

**Docker Compose**
```bash
# create a .env file that contains the variables from the table above, e.g.
# BOT_TOKEN=xxxx
# API_ID=123456
# API_HASH=xxxx
# OWNER_ID=123456789
# KUKU_REFRESH_TOKEN=xxxx
docker compose up -d --build
```

**Plain Docker**
```bash
docker build -t kukufm-bot .
docker run -d --env-file .env -p 8080:8080 --name kukufm-bot kukufm-bot
```

**Local / VPS (no Docker)**
```bash
sudo apt install -y ffmpeg python3 python3-venv     # ffmpeg is optional (imageio-ffmpeg is a fallback)
bash start.sh
```
`start.sh` creates a virtualenv, installs `requirements.txt` and runs `python -u bot.py` (a `.env` file is required).

---

## 🐍 Python version, build & start commands

| Item | Value |
|---|---|
| **Python version** | **3.12** (`python:3.12-slim` in the Dockerfile, `python-3.12.1` in `runtime.txt`) |
| **Build command** | `pip install -r requirements.txt` (Docker builds use the `Dockerfile`) |
| **Start command** | `python bot.py` (`python -u bot.py` in `start.sh`) |
| **System package** | `ffmpeg` (installed by the Dockerfile / `Aptfile`, or bundled through `imageio-ffmpeg`) |
| **Telegram library** | `kurigram` (a Pyrogram fork that supports coloured buttons) – do **not** install `pyrofork` next to it |

---

## 🔑 Keeping the KuKuFM token fresh

1. Send `/set_kuku_referral_token <token>` (owner / admin). The bot answers with the token owner ID, the **real expiry (IST)** and the **time left**, all read from the token.
2. The new token is used **immediately** by every download – including ones that are already running – and the old token is deleted from the database, MongoDB and the environment.
3. Send `/remindexpiry` (owner) at any time to see how long the token is still valid.
4. **24 hours before expiry** the bot sends the owner a message with the old token and its expiry time.
5. If a token has no `exp` inside (not a normal token), expiry is estimated as *time it was set + 15 days*.

---

## 🧰 Troubleshooting

| Problem | Fix |
|---|---|
| Bot does not answer | Check the logs; make sure `BOT_TOKEN`, `API_ID`, `API_HASH` are correct and only **one** instance is running. |
| `Token refresh failed (401)` / only previews download | The KuKuFM token expired – set a new one with `/set_kuku_referral_token`. |
| Plays / Rating show `N/A` | KuKuFM does not publish them for that story. |
| Titles show only one language | The translation services were unreachable; the logs show `[title] …` lines with the reason. |
| `File name too long` | Update to the latest version (long Tamil / Hindi names are shortened safely). |
| Everybody is asked to join but joining is not detected | The bot must be an **admin** in every required channel (add it as admin with *Invite Users*) and the `chat_id` must start with `-100`. Owner gets an alert DM when a channel cannot be checked. |
| Data disappears after a redeploy | Set `MONGO_URL` (Render / Heroku have temporary disks). |
| ffmpeg not found | Use the Docker deploy, or keep `imageio-ffmpeg` in `requirements.txt`. |

---

## 🗂 Project structure

```
bot.py            – all Telegram handlers, story card, download wizard, pause / resume
downloader.py     – KuKuFM API client, token handling, ffmpeg download (cancel-aware)
show_meta.py      – plays / rating, English + local titles, English genres, translation helpers
pause_store.py    – paused stories (per user, stored in the settings DB / MongoDB)
forcesub.py       – Force Subscribe: join gate, leave DM, /approval, channel management
token_expiry.py   – token expiry maths (IST), 24 h reminder bookkeeping
rich_card.py      – Telegram Rich Message cards (native table, premium emoji)
premium_emoji.py  – premium emoji + coloured button helpers
emoji_config.py   – emoji → premium emoji ID table
admin_db.py, mongo_db.py, cache_db.py – SQLite / MongoDB storage
helpers.py, table_format.py, ffmpeg_setup.py, keep_alive.py, config.py
Dockerfile, heroku.yml, Procfile, Aptfile, runtime.txt, app.json, render.yaml
```

---

<div align="center">Made with ❤️ – enjoy the stories! 🎧</div>
