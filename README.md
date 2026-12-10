# reel-liseer

A Telegram bot I made because I got tired of opening links people send in Telegram groups. Now you can add the bot to your group and it will download the videos and send them back to the group for you.

This bot is privacy-first, so it doesn't save any user data or keep track of who uses it.

You can add the bot to any group and use it without worrying about it storing information about the people using it.

## Try it

[**@Reel_Liseer_bot**](https://t.me/Reel_Liseer_bot)

## Setup

### Clone

```bash
git clone https://github.com/HamzaSyrage/reel-liseer.git
cd reel-liseer
```

### Using uv

Install [uv](https://docs.astral.sh/uv/) if you don't have it:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Install dependencies:

```bash
uv sync
```

Run:

```bash
uv run python src/reel_liseer/main.py
```

### Using Python + venv + pip

Generate `requirements.txt` from the lock file:

```bash
uv export --format requirements-txt --output-file requirements.txt
```

Create and activate a virtual environment:

```bash
python3 -m venv .venv
source .venv/bin/activate
```

Install dependencies:

```bash
pip install -r requirements.txt
```

Run:

```bash
python src/reel_liseer/main.py
```

## Environment

Create a `.env` file:

```env
TELEGRAM_BOT_TOKEN=
# polling/webhook
BOT_MODE=polling
WEBHOOK_URL=
WEBHOOK_PATH=telegram
PORT=8000
```

Get `TELEGRAM_BOT_TOKEN` from [@BotFather](https://t.me/BotFather) using `/newbot`.

### Resource limits

This bot is tuned to run on a very small instance (0.5 vCPU / 512 MB):

- Downloads, transcodes and uploads are **serialised** (`MAX_CONCURRENT_JOBS=1`).
- Uploads are **streamed from disk**, so a large video never sits in memory.
- ffmpeg thread counts are **pinned** (`FFMPEG_THREADS`), because ffmpeg otherwise spawns
  a thread per *host* core, which thrashes a throttled container.
- YouTube's JS challenges run on the **lightest JS runtime available** (quickjs → node → deno, override
  with `JS_RUNTIME`): deno's V8 process gets OOM-killed (`returncode: -9`) on 512 MB, so when deno is
  the chosen runtime it runs `--jitless` (`JS_JITLESS=0` disables).
- Videos that need re-encoding keep their resolution and are encoded with
  `veryfast`/`CRF 26`.
- Leftover files from a crash are cleared on startup.

Every value in `.env.example` is overridable through the environment.

## Cookies & admin page

Hosted IPs are blocked by YouTube/TikTok without login cookies. Set `ADMIN_USERNAME`/`ADMIN_PASSWORD`, open `/admin` and log in
and upload a cookies.txt (universal or per site). The page/API are disabled while `ADMIN_PASSWORD` is empty.
Full instructions, including persistence on Render: [COOKIES.md](COOKIES.md).

## Commands
 
| Command | Description |
| --- | --- |
| `/start` | Start the bot |
| `/ping` | Check the bot is running |
| `/options <URL>` or `/o` | Pick the download format |
| `/verbose <URL>` or `/v` | Send the video with a detailed caption (title, uploader, duration, resolution, size, link). Any error is reported with the step that failed |
 
Send `/options` or `/verbose` without a link and the bot will wait for the link in your next message.
You can also just send a supported link and the bot downloads it.
