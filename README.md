# MEGA → Telegram → Channel (Railway) — V2

Owner-only bot. Send a modern public MEGA folder or file link, including its decryption key. It downloads the complete folder to temporary disk, traverses subfolders, uploads originals up to 2,000,000,000 bytes to your bot's private chat and forwards each document to your channel. Larger originals are split into byte-exact 1,900,000,000-byte parts (.001, .002, …). No size-based skipping. No user account session required for public MEGA links. Use only files you are authorized to redistribute.

## V2 download commands

- Send a complete public MEGA link directly, or `/download https://mega.nz/folder/ID#KEY` (also `/mega LINK`). Both download, upload, split as needed and forward automatically.
- `/status` reports the latest job phase. During download the bot sends elapsed time every 30 seconds and an aggregate MEGAcmd transfer summary when its output is recognized. A total size or percentage is not guaranteed while downloading; the exact downloaded size is reported after completion.
- The official MEGAcmd downloader is installed by the Dockerfile. No MEGA login is required for supported public links; transfer quotas still apply.
- Existing deployment: replace the worker repository files with V2, retain both services and existing variables, then redeploy the worker. No new secrets needed.

## Railway setup

1. Create a new bot in Telegram @BotFather using /newbot. Keep its token private. Send /start to the new bot. Obtain your numeric Telegram user ID from a trusted ID bot (or your bot's getUpdates before switching to local API). Add your bot to the destination channel as an administrator with Post Messages permission. Use @channelusername for public channels, or the numeric -100… ID for private channels.
2. Get your API ID and hash at https://my.telegram.org under API development tools. These are different from your BotFather token. A new bot is recommended. If migrating an existing bot, stop any existing bot process and call logOut on the official cloud Bot API once before switching: POST https://api.telegram.org/botYOUR_TOKEN/logOut (keep the token private, do not paste into shared logs). https://core.telegram.org/bots/api#logout
3. Create a Railway project. Add a Docker Image service using `aiogram/telegram-bot-api:latest`, name the service exactly `telegram-api`. Do not create a public domain. In Variables → Raw Editor paste `api.env.example` with your real API ID and hash. Leave local mode enabled. The API listens on private IPv6 port 8081. Optionally attach persistent volume to `/var/lib/telegram-bot-api` for Telegram server state. The service also needs temporary disk for incoming multipart uploads.
4. Extract this ZIP, upload all project files to the root of a private GitHub repo (including Dockerfile and requirements.txt). Do not upload secrets or a filled .env. Create a second Railway service in the SAME project and environment from that repo; name it `mega-bot`. Railway uses the Dockerfile. No public domain needed. Use a single replica. Build targets Linux amd64 (MEGA's Debian package). Paste `.env.example` in Variables → Raw Editor and replace BOT_TOKEN, OWNER_ID, CHANNEL_ID. Keep BOT_API_URL as provided if the API service name is unchanged.
5. Watch the logs. Once `Bot started` appears, send /start and /check in your private bot chat, then send a small MEGA folder link that you control. Confirm it appears both in the private chat and in your channel. Then test a file larger than 2 GB. /status reports job phase; only one job runs at a time.

## Rejoining split files

Download every part into the same folder. Each is a raw binary segment, not a playable standalone video or compressed archive. On Android use a file tool supporting split-file joining, or use Python with the provided script:

`python join_parts.py "movie.mp4.001"`

Linux/macOS: `cat movie.mp4.001 movie.mp4.002 movie.mp4.003 > movie.mp4` (include every part in numerical order). Windows: use 7-Zip File Manager's Combine files option on the first part, or Python script. Verify you have all parts using the part count in Telegram captions before joining.

## Storage / limits

This version downloads the whole MEGA folder before upload. Allow free disk at least the folder size plus 1.9 GB and overhead on the worker, and at least a few GB on the API service for upload buffering. Railway's free plan has insufficient default disk for large transfers; check paid plan limits and costs. If needed, attach a worker volume and set DOWNLOAD_DIR to a directory under its mount. Both services consume resources and network traffic. MEGA public-link transfer quotas still apply; the bot does not bypass them. Restart interrupts active jobs; no persistent resume or cross-job deduplication. If an error occurs, already uploaded/forwarded files remain in Telegram; the bot reports partial completion, and cleans worker job files. Abrupt termination can leave temporary files until cleanup/redeploy. A repeated link may cause duplicates. Do not send links from untrusted sources. The bot accepts only the configured owner's private chat.

## Verification

Local tests cover link validation, exact byte splitting/rejoin and mocked upload/forward behavior. Docker image build, real MEGA transfer and live Telegram/Railway deployment require your own credentials and are not verified here.

References: https://core.telegram.org/bots/api#using-a-local-bot-api-server ; https://github.com/meganz/MEGAcmd ; https://github.com/aiogram/telegram-bot-api ; https://docs.railway.com/deployments/reference
