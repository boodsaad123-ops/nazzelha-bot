# Video Downloader Telegram Bot

Telegram bot: send a TikTok / Instagram / Facebook / YouTube link, get the video back in best quality.

- Python 3.12, aiogram 3, yt-dlp, ffmpeg. Single file: `bot.py`.
- Picks best quality (prefers H.264/MP4 so Telegram plays it inline). TikTok: yt-dlp's default pick is the non-watermarked stream.
- Telegram bots can upload max 50MB. If the best file is bigger, the bot retries at 720p, 480p, 360p, 240p. If still too big, it says so.
- Per link, buttons: best-quality video or MP3 audio only.
- TikTok photo slideshows (/photo/ links): buttons for separate images + song, or one merged video (images + song). Uses the third-party tikwm.com API because yt-dlp does not support photo posts; if that service is down, this feature fails.
- Send a photo + an audio file (any order) and the bot merges them into a video (static image + audio). Telegram limits bot downloads to 20MB per file.
- Rate limit: 5 videos / 10 min per user, one at a time per user (edit `RATE_COUNT`, `RATE_WINDOW`).
- Arabic UI. Private/deleted/unsupported links get a clear Arabic message.

## Environment variables
| Name | Required | Meaning |
|---|---|---|
| BOT_TOKEN | yes | token from @BotFather |
| ALLOWED_USER_IDS | no | comma-separated Telegram user IDs; if set, only they can use the bot |
| COOKIES_B64 | no | base64 of a Netscape cookies.txt (helps with YouTube/Instagram blocks) |
| MAX_PARALLEL | no | simultaneous downloads (default 2) |

## Run locally
    pip install -r requirements.txt   # and install ffmpeg
    BOT_TOKEN=xxx python bot.py

## Docker
    docker build -t vidbot . && docker run -d --restart=always -e BOT_TOKEN=xxx vidbot

## Known limits (be honest with users)
- Cloud/datacenter IPs get blocked by YouTube and Instagram sometimes ("sign in to confirm you're not a bot"). Fix: set COOKIES_B64 from a throwaway account, or run from a home/residential connection.
- Sites change often. Keep yt-dlp current: redeploy (the Dockerfile installs the latest yt-dlp on each build) when downloads start failing.
- Private videos, stories needing login and age-restricted content will fail.
- Not tested against live sites from the build sandbox (no network there); code compiles and imports with aiogram 3.31 / yt-dlp.
- Download only content you have the right to save.
