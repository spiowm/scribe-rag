# Deployment

Start with the [setup in the README](../README.md#setup). [Compose](../docker-compose.yaml) runs the internal `backend`, the Telegram `bot` and the public `mcp` endpoint. The backend applies database migrations on start, and the other two wait until it is healthy.

Keep the backend at one Uvicorn worker: the per-user request slots and the agy concurrency limit live in its memory. Expose only `mcp` to the internet, and keep the backend, PostgreSQL and Qdrant on loopback or a private network.

## Source configuration

| Setting | Value |
| --- | --- |
| `GOOGLE_DRIVE_GENERAL_ID` | Shared drive that every member can search; required before the first Drive sync |
| `GOOGLE_DRIVE_GENERAL_FOREIGN` | Other drives whose files become general through shortcuts on the general drive |
| `GOOGLE_DRIVE_IDS` | Work drives, searchable only by people who have access to them in Drive |
| `GOOGLE_DRIVE_PAUSED_IDS` | Work drives to hide and stop syncing without deleting their index |
| `GOOGLE_DRIVE_FULL_MEMBERS_GROUP` | Google group that everyone with Full or Alumni status belongs to |
| `GOOGLE_DRIVE_ADMIN_GROUP` | Infrastructure group to leave out of access suggestions |
| `NOTION_DATABASE_IDS` | Notion databases to index as tables, as `id` or `id:relation-property` to split by that property |
| `MONGO_DB`, `MONGO_USERS_COLLECTION` | Where the member directory lives |
| `TELEGRAM_BOT_USERNAME` | Your bot, for MCP sign-in and the sticker catalog |

Lists are comma-separated. The [environment template](../.env-example) and [backend settings](../backend/src/config.py) describe the rest. Compose passes only the variables it lists, so add any other one to the service that reads it.

- Give the Google service account access to the drives and enable the Drive and Docs APIs in its project.
- Give the MongoDB user read-only access.
- Removing a drive from the configuration deletes its documents from the index at the next sync. To stop syncing it for a while, keep it in `GOOGLE_DRIVE_IDS` and add it to `GOOGLE_DRIVE_PAUSED_IDS`.

## Coolify

1. Create a Docker Compose application from `docker-compose.yaml` and add the required values from the [environment template](../.env-example).
2. Route the public domain to port 8000 of the `mcp` container. Set `MCP_PUBLIC_URL` to that HTTPS origin without a trailing slash.
3. Keep persistent storage for PostgreSQL, Qdrant and the agy home directory. Restore PostgreSQL and Qdrant from the same backup.
4. After the deployment, check that the backend applied its migrations and that `/health` answers on the public domain. Then [sign in to agy](#sign-in-to-agy) and send the bot a question.

A push to the watched branch deploys it. [Automatic deployments](https://coolify.io/docs/applications/deployments/automatic-deployments)

Coolify gives every service all application variables. Compose therefore overrides the secrets that `bot` and `mcp` do not need with the word `unused`; an empty string would be replaced by the real value. Extend those lists when you add a secret.

## Telegram bot

Configure the bot in BotFather:

| Command | Value | Reason |
| --- | --- | --- |
| `/setjoingroups` | Disable | The bot answers messages only in private chats |
| `/setinline` | Any placeholder | Questions and stickers from other chats |
| `/setinlinefeedback` | 100% | Without it Telegram does not say which message to turn into the answer |

The account in `ADMIN_TELEGRAM_ID` gets failure alerts and these commands:

- `/admin` shows usage, problems and the remaining agy quota.
- `/autosync 24` syncs Notion, Drive and drive permissions every 24 hours; `/autosync off` stops it. It is off until you set it.
- `/access` shows who can search which drive. Send the bot a CSV export of a Google group to update its members.
- `/stickers_reload` reads a new sticker catalog without a restart.

### Member access

The bot recognises members by their use of the infobook bot or by the Telegram nickname in the directory, and asks everyone else for a phone number. A dropped nickname can pass to a stranger, so keep the directory current; `/admin` lists outdated ones.

To revoke access, correct the directory first, then delete the person's row from `users`. This also deletes their chats and MCP sessions.

### Sticker catalog

Stickers are optional: without a catalog for your bot they stay off, and `/admin` says so. The `best-stickers` project builds the catalog with the token of the same bot, because Telegram file IDs work for one bot only:

```bash
uv run best-stickers add https://t.me/addstickers/PackName
uv run best-stickers publish
```

Set `STICKERS_INDEX_R2_KEY` to the object key in the R2 bucket, or `STICKERS_INDEX_PATH` to a local file. For every private reply, a Gemini API model picks a sticker or meme, which takes about 5k input tokens. To avoid that cost, pass an empty `STICKER_PICKER_MODEL` to the backend, and a formula picks instead.

## Mailing-list archive

Import a Google Takeout of the group from `backend/`. `load` makes no API calls; `index` embeds the first message of each thread with the Gemini API and can be resumed. `--dry-run` shows the token count first.

```bash
uv run --env-file ../.env python -m src.ingestion.mail load /path/to/topics.mbox
uv run --env-file ../.env python -m src.ingestion.mail index --since 2025-01-01 --dry-run
uv run --env-file ../.env python -m src.ingestion.mail index --since 2025-01-01
```

New messages come from a mailbox subscribed to the group with "All email" delivery:

1. In a Google Cloud project of the mailbox's Workspace, enable the Gmail API and set the OAuth consent screen to Internal. Tokens of an external app in testing expire after seven days.
2. Create an OAuth client of type Desktop app and download its JSON.
3. From `backend/`, sign in as the mailbox, then put the content of the resulting file into `GMAIL_TOKEN_JSON`.

```bash
uv run python -m src.connectors.gmail authorize /path/to/client.json gmail-token.b64
```

The backend checks the mailbox every `MAIL_SYNC_MINUTES` (60 by default).

## Sign in to agy

`AGY_MODEL` has no default; `agy models` lists the choices. The sign-in is stored in a keyring on the agy home volume and survives redeploys. Stop the backend first, because only one keyring daemon can use the volume. Open the URL that agy prints and paste the code back into the terminal.

With Compose, from the repository root:

```bash
docker compose stop backend
docker compose run --rm -e TERM=xterm-256color --no-deps backend agy
docker compose start backend
```

On a Coolify host, take the backend container name from `docker ps`:

```bash
BE='replace-with-backend-container-name'
IMG=$(docker inspect --format '{{.Config.Image}}' "$BE")
VOL=$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/home/app"}}{{.Name}}{{end}}{{end}}' "$BE")
docker stop "$BE"
docker run --rm -it -e TERM=xterm-256color -v "$VOL:/home/app" "$IMG" agy
docker start "$BE"
```

If the deployment sets `KEYRING_PW`, pass the same value to the one-off container. When answers fail later, look at `/admin` and the backend logs, and sign in again if agy is signed out. To answer with the paid Gemini API whenever agy fails, add `AGY_FALLBACK_TO_API=true` to the backend.

## Host development

Install [uv](https://docs.astral.sh/uv/) and start the databases from the root:

```bash
docker compose up -d --wait postgres qdrant
```

Run the backend and the bot in separate terminals:

```bash
cd backend
uv run --env-file ../.env alembic upgrade head
uv run dev.py
```

```bash
cd bot
uv run --env-file ../.env python -m src.main
```

The backend runs agy with `AGY_HOME` as its home directory (`~/.agy-bot` by default), so sign in there: `HOME=~/.agy-bot agy`.
