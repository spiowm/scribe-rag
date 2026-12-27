# Deployment

The [README](../README.md#setup) lists the variables required by [Compose](../docker-compose.yaml). The backend, Telegram bot and public MCP endpoint run as separate services. The backend owns database migrations and uses one Uvicorn worker because its per-user request slots and the agy concurrency limit live in process memory.

## Source configuration

Set the Drive source IDs and any group mappings through Compose or in the environment of the corresponding host processes. Notion sync uses the pages visible to the integration token and any databases configured for table ingestion. Give the Google service account access to the selected Drive folders, and enable both the Google Drive API and the Google Docs API in its Cloud project. Drive sync reads Google Docs with several tabs through the Docs API, because the Drive export drops the tab titles.

| Setting | Services | Value |
| --- | --- | --- |
| `GOOGLE_DRIVE_GENERAL_ID` | Backend | Shared drive indexed as general |
| `GOOGLE_DRIVE_GENERAL_FOREIGN` | Backend | Comma-separated IDs of other drives whose files can be indexed as general through shortcuts on the general drive |
| `GOOGLE_DRIVE_IDS` | Backend, MCP | Comma-separated IDs for additional work drives |
| `GOOGLE_DRIVE_GENERAL_FOREIGN_LABEL` | Backend | Optional display label for the additional general sources |
| `GOOGLE_DRIVE_FULL_MEMBERS_GROUP` | Backend, MCP | Optional Drive group granted by Full or Alumni status |
| `GOOGLE_DRIVE_ADMIN_GROUP` | Backend, MCP | Optional infrastructure group omitted from access suggestions |
| `GOOGLE_DRIVE_PAUSED_IDS` | Backend, MCP | Comma-separated work drive IDs to suspend |
| `NOTION_DATABASE_IDS` | Backend | Comma-separated Notion databases to index as tables, optionally using `id:relation-property` to group rows |
| `MONGO_DB`, `MONGO_USERS_COLLECTION` | Backend, MCP | Database and collection for member lookups |
| `R2_BUCKET` | Backend | Bucket used to serve meme images |
| `PUBLIC_URL` | MCP | Public MCP base URL. The service gets it from `MCP_PUBLIC_URL` in the checked-in Compose file. |
| `TELEGRAM_BOT_USERNAME` | Backend, MCP | Bot username for the sticker catalog and for MCP login codes |
| `MCP_URL` | Bot | Public URL including `/mcp`, shown by `/mcp_login`. Compose builds it from `MCP_PUBLIC_URL`. |

Use a MongoDB account with read-only access to the member directory. Keep PostgreSQL, Qdrant and the internal backend on loopback or a trusted private network. The backend also checks `X-Internal-Token`. Generate a shared value for the backend and bot with `openssl rand -hex 32`. Expose only the OAuth-protected MCP service to external clients.

Set `GOOGLE_DRIVE_GENERAL_ID` before syncing Drive. Indexed drive access depends on the configured group mappings and the permissions returned by Drive. Review those settings before syncing work drives. Keep the full intended source list during sync, since removing a source from the configuration can remove its indexed documents.

To pause a work drive, keep its ID in `GOOGLE_DRIVE_IDS` and add it to `GOOGLE_DRIVE_PAUSED_IDS` for both the backend and MCP. The services hide that drive from lookup and settings while sync preserves its existing extracted text and vectors. Remove the ID from the pause list and run an incremental sync to bring the drive up to date. The common sources use a shared scope and require separate configuration.

## Coolify

1. Create a Docker Compose application pointed at `docker-compose.yaml`. Add the required values from the [environment template](../.env-example) as runtime variables in Coolify. Set `MCP_PUBLIC_URL` to the HTTPS origin assigned to the `mcp` service, without a trailing slash. Route that domain to port 8000 on the MCP container. [Coolify environment variables](https://coolify.io/docs/applications/configuration/environment-variables)
2. Keep persistent storage for PostgreSQL, Qdrant and the agy home directory. If restoring an existing deployment, restore PostgreSQL alongside Qdrant and verify that the configured alias points to the restored collection.
3. Check the backend startup logs for successful migrations. Verify the expected environment variable names without printing secret values. Check `/health` on the MCP origin and complete a Telegram sign-in before connecting your MCP client.

The checked-in Compose file passes through the settings it lists under `environment`. Add other overrides under the service that consumes them, or confirm Coolify has injected them into that service. Coolify also adds an `env_file` with all application variables to every service. Values under `environment` take precedence, so the Compose file sets the secrets that the public `mcp` service and the `bot` service do not use to the placeholder `unused`. An empty string would not work: Coolify replaces an empty value with the application variable of the same name. Keep that list in sync when adding a secret. Set `AGY_MODEL` to the agy chat model (`agy models` lists them); it has no default, and while it is empty the backend refuses agy answers and reports the reason in `/admin`. Set `AGY_FALLBACK_TO_API=true` only to opt in to Gemini API fallback. The separate `LLM_PROVIDER=gemini` setting selects Gemini API answers directly. [Backend settings](../backend/src/config.py)

Review the application's deployment policy before pushing changes to its watched branch. [Coolify automatic deployments](https://coolify.io/docs/applications/deployments/automatic-deployments)

### Scheduled sync

The backend syncs Notion and Drive and then refreshes drive permissions on its own schedule. The bot owner sets the interval with `/autosync <hours>` and turns it off with `/autosync off`; `/autosync` alone shows the interval and the result of the last run. Auto-sync is off until the owner sets an interval. The interval and the time of the last run are stored in Postgres, so a redeploy does not start an extra sync. Sync is incremental: it extracts changed files and embeds only changed documents. [Auto-sync](../backend/src/ingestion/autosync.py)

## Sticker catalog

The optional sticker catalog enables inline search for linked BEST members and lets the bot send a relevant sticker while it generates a private-chat reply. Inline search uses all cataloged stickers. Automatic selection offers a model stickers with `standalone_score == 3` and the closest photo memes, so every private reply gets a reaction (details below). The reaction carries a button that opens inline sticker search in the same chat, the way the `via @bot` label on an inline result does, so people discover the search. A member turns the reaction off or back on with `/stickers`; while it is off, the backend skips the selection entirely, and inline search keeps working.

Build and upload the catalog from the `best-stickers` project. It needs the token of the target bot, because Telegram file IDs are specific to that bot. [Telegram Bot API](https://core.telegram.org/bots/api#sending-files)

```bash
uv run best-stickers add https://t.me/addstickers/PackName
uv run best-stickers publish
```

Then the bot owner sends `/stickers_reload` to the bot. The backend reads the catalog again without a restart and replies with the number of stickers before and after; if the new file cannot be loaded, the previous catalog keeps working.

For Compose, the catalog lives in the existing private R2 bucket; set `STICKERS_INDEX_R2_KEY` to its object key, which defaults to `stickers/best_lviv_assistant_bot.npz`, the catalog of the production bot. Set it to a non-existent key to disable stickers; `/admin` then reports that the catalog did not load. For host development, set `STICKERS_INDEX_PATH` to the local file instead, or leave both settings empty to disable stickers. Set `TELEGRAM_BOT_USERNAME` to the target bot username in the backend environment. The backend validates the username and model at startup and on reload. Automatic selection asks `STICKER_PICKER_MODEL` (default `gemini-3.8-flash`, thinking level `STICKER_PICKER_THINKING`, default `low`) to choose one sticker or photo meme from about 50 candidates through the Gemini API, roughly 5k input tokens per message; `STICKER_PICKER_BACKUP_MODEL` (default `gemini-3.5-flash` with `minimal` thinking) starts at the same time, and its choice is used when the main model has not answered within 4.5 seconds. When both fail or take longer than 7 seconds, the similarity formula is used, and when it finds nothing, a generic reaction sticker is sent, so every private reply gets a reaction. Set `STICKER_PICKER_MODEL` to an empty value to use only the formula.

The backend serves the catalog only to the Telegram bot ID recorded in the artifact. Enable inline mode with `/setinline` in BotFather for that bot. Verify a linked account can find a sticker from another chat and an unlinked account sees the membership prompt. Ordinary Telegram messages still use the private chat with the bot.

## Inline questions

`@bot question` in any chat offers to ask the bot there. Choosing a row posts the question on behalf of the person, and the bot edits that message into the answer, so it does not have to be a member of the chat. "Ask" searches the general scope, the member directory and the mailing list; "Ask with my drives" also uses the drives the person has access to and has not turned off in `/drives`. Everyone in the chat sees the answer. The question does not see the private conversation with the bot and does not become part of it: it gets its own row in `chat_sessions` with `inline` set, and `messages.run` keeps the mode under `inline`.

Stickers share the inline field: a query that starts with `)` searches them. Inline mode needs `/setinline` in BotFather, and questions also need `/setinlinefeedback` at 100%, because Telegram reports the message to edit only with feedback on. It works for linked members only. [Inline questions](../bot/src/handlers/inline_ask.py)

## Inline usage log

The backend records every page of inline sticker results in `inline_searches`: who searched, the query, the chat type and the results in order. Telegram sends a query on almost every keystroke, so a row is a typing state rather than a finished question. With inline feedback on (`/setinlinefeedback` in BotFather, set to 100%), the bot also reports what the person posted; the backend stores it in `inline_choices` with its position in the results. Telegram does not tell the bot which chat a result went to, only its type. Each private reply also keeps the reaction it got (sticker `file_unique_id` or meme ID) under `media` in `messages.run`. `/admin` shows how many people used inline search, how many results they sent, and the queries most often followed by a choice. [Inline log](../backend/src/repository/inline_log.py)

## Member access

On the first request from an unknown Telegram account, the backend looks for its owner in the member directory. It accepts an account that has used the infobook bot under a nickname from the directory (`search_logs` in MongoDB), or one whose current nickname is there. The person gets access at once, with the drives of that directory record. `users.linked_via` keeps the reason: `infobook_id`, `nick` or `phone`.

The bot still asks for a phone number when nothing matches, when the signs point to different people, or when the member is already linked from another account. A nickname can pass to a stranger after its owner drops it, so keep nicknames in the directory current; `/admin` lists the outdated ones.

To revoke access, fix the nickname in the directory and delete the row from `users`; this also deletes that account's chats. The next message is checked again. [Recognition](../backend/src/repository/users.py)

## Links from the infobook bot

A person's card in the infobook bot links to `https://t.me/<bot>?start=ib_<key>`. The key is a hash of the name from the member directory (`card_key` in [`mongo.py`](../backend/src/connectors/mongo.py)), because the directory import recreates MongoDB ids every night. Both bots compute it, so change the formula in both at once. A recognised member sees the question about that person and gets the answer. Anyone else is asked for a phone number first, and the question is asked right after confirmation. The pending question lives in the bot's memory: after a restart the person has to tap the card again.

Every Start press is stored in `bot_starts` with its origin (`infobook`, `mcp_login` or none), including people who never share a phone number. `/admin` shows how many people pressed Start in the last seven days, how many of them are still not linked, and how many times a card was opened. A bot can write only to people who have started it, so this table also shows who a broadcast can reach.

Answers requested from a card carry `"source": "infobook"` in `messages.run`:

```sql
select date_trunc('week', m.created_at)::date as week,
       count(*) as answers, count(distinct s.user_id) as people
from messages m join chat_sessions s on s.id = m.session_id
where m.run->>'source' = 'infobook'
group by 1 order by 1;
```

## Weekly digest

`/digest` shows a member their last seven days: new mailing-list threads, marked when the first letter names the member, mentions of the member in new documents, and new documents grouped by drive. Drives that match a current position come first. A button under the report subscribes the member to receive it every Monday at 10:00 Kyiv time. The subscription is off by default, and only the member can turn it on; it turns off when the member blocks the bot. The backend decides who is due and the bot sends, so a bot that was down for more than 12 hours after the scheduled time skips that week.

The digest does not use the model. It reads PostgreSQL with the same drive permissions and `/drives` choices as search. Spreadsheets and documents that name more than 15 active members count as lists, not as mentions. Only documents first stored after the `documents.created_at` column was added count as new, so the drive section fills up over the first week. [Digest](../backend/src/digest.py)

## Mailing-list archive

`search_mail` searches the archive of the Google Group named in `MAIL_GROUP` (default `best-lviv`). Only the first message of each thread is embedded, into the Qdrant collection `QDRANT_MAIL_COLLECTION` (default `mail`). Replies stay in the `mail_messages` table, and `get_document` returns the whole thread. Attachments are not imported: results list their names and link to the message in Google Groups. Without a query, `search_mail` lists the newest threads of a period straight from PostgreSQL. Results come ten letters per `page`; with names in `terms`, `total` counts the letters that contain them. [Mail import](../backend/src/ingestion/mail.py)

Import a Google Takeout of the group from `backend/`. `load` parses the mbox into PostgreSQL without any API calls. `index` embeds first messages with the Gemini API and skips those already in the collection, so it can be resumed or run for one period first. A run without `--since` and `--until` also removes messages that are no longer the first of their thread or have lost their text. It does not re-embed a message whose text changed, so after a parser change delete the collection and run `index` again. `--dry-run` reports messages, chunks and cl100k tokens without embedding.

```bash
uv run --env-file ../.env python -m src.ingestion.mail load /path/to/topics.mbox
uv run --env-file ../.env python -m src.ingestion.mail index --since 2025-01-01 --dry-run
uv run --env-file ../.env python -m src.ingestion.mail index --since 2025-01-01
```

Where the archive had already lost the Cyrillic (U+FFFD stored as `пїЅ` or `ï¿½`, or bare `�` in place of most letters), the message is kept without that text, so its thread is not embedded. Until the collection exists, a `search_mail` query reports the archive as unavailable.

### New messages

The backend fetches new messages of the group from a mailbox subscribed to it with "All email" delivery, through the Gmail API with the read-only scope, every `MAIL_SYNC_MINUTES` (default 60). It reads from three days before the newest message in the archive, stores them like the import does and embeds first messages of new threads. A reply joins the thread of the message it references; a message without known references starts a thread keyed by its Gmail thread. [Mail sync](../backend/src/ingestion/mail_sync.py)

The token belongs to the mailbox user, not to a service account: domain-wide delegation of `gmail.readonly` would open every mailbox of the domain. Create the OAuth client in a Google Cloud project of the mailbox's Workspace with an Internal consent screen, because an external app in testing gets refresh tokens that expire after seven days.

1. In the project, enable the Gmail API, set the OAuth consent screen to Internal and create an OAuth client of type Desktop app. Download its JSON.
2. From `backend/`, sign in as the mailbox. The command writes the token in base64 to the given file with owner-only permissions.

```bash
uv run python -m src.connectors.gmail authorize /path/to/client.json gmail-token.b64
```

3. Put the file's content into `GMAIL_TOKEN_JSON` for the backend only and restart it. Without the variable, the backend does not sync mail. The last result is stored in the `settings` table under `mail_sync`.

## Sign in to agy

The [backend entrypoint](../backend/docker/entrypoint.sh) starts D-Bus and gnome-keyring. The keyring lives in the agy home volume. Stop the backend before starting the interactive container so a single keyring daemon can access the volume during sign-in.

For a local Compose deployment, run the following commands from the repository root.

```bash
docker compose stop backend
docker compose run --rm -e TERM=xterm-256color --no-deps backend agy
docker compose start backend
```

Open the URL printed by agy and enter the authorization code into the terminal. Start the backend again after the login command exits.

On the Coolify host, find the exact backend container with `docker ps -a`. Replace the example name below with that container name. The commands use its deployed image and the volume mounted at `/home/app`.

```bash
BE='replace-with-backend-container-name'
IMG=$(docker inspect --format '{{.Config.Image}}' "$BE")
VOL=$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/home/app"}}{{.Name}}{{end}}{{end}}' "$BE")
```

Once both values identify the expected running image and named volume, sign in interactively.

```bash
docker stop "$BE"
docker run --rm -it -e TERM=xterm-256color -v "$VOL:/home/app" "$IMG" agy
docker start "$BE"
```

The entrypoint generates a keyring password and stores it in the volume when `KEYRING_PW` is empty. If the deployment sets an explicit password, pass the same `KEYRING_PW` to the one-off container through a protected env file. On SELinux hosts, use shared labeling (`:z`) if relabeling is needed.

On startup the backend also writes `.gemini/antigravity-cli/settings.json` in the agy home. It adds deny rules for shell commands, file access and URL tools and sets `telemetryEnabled` to false, keeping any other keys. agy 1.2.10 has no rule for its built-in web search, so `search_web` stays available. The setting is not a substitute for the data-usage settings of the Antigravity account. [Settings writer](../backend/src/generation/agy_process.py)

If agy answers fail, check the backend logs for authentication errors and repeat sign-in if needed. `/admin` shows how much of the five-hour and weekly agy quota is left, read with `agy -p /usage`, which makes no model call; if agy is signed out, that line shows the error instead. The quota belongs to the account, so other agy sessions of the same account count too. The home volume preserves the keyring across container replacements. The reply footer shows the answering provider when a response succeeds.

## Host development

Install [uv](https://docs.astral.sh/uv/) and run the storage services from the root. Use separate terminals for the backend and bot commands.

```bash
docker compose up -d --wait postgres qdrant
```

```bash
cd backend
uv run --env-file ../.env alembic upgrade head
uv run dev.py
```

```bash
cd bot
uv run --env-file ../.env python -m src.main
```

For host-side agy, install the CLI and sign in with the same home directory that the backend uses for the subprocess. See `AGY_HOME` in [backend settings](../backend/src/config.py) and subprocess environment setup in [agy process](../backend/src/generation/agy_process.py).

### Let agy run the tool loop (experimental)

By default the backend runs the loop and asks agy for one step at a time. With `AGY_MCP_URL` set, agy runs the loop itself and calls the bot's tools over an internal MCP endpoint at `/agent/mcp`. The URL must point back to the same backend process through `127.0.0.1`, for example `http://127.0.0.1:8000/agent/mcp`. Every reply gets its own random token, which carries the asker's drive access and stops working when the reply ends. Leave the variable empty to turn the mode off. See [agent MCP](../backend/src/generation/agent_mcp.py).
