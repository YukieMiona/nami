# Nami

Nami is a Telegram bot. In a group chat, she operates as a member. She reads the chat and replies when she has something to add. She remembers members, and she has a plan and a mood for each day.

She runs on Python, [aiogram](https://docs.aiogram.dev/) and SQLite, and uses any OpenAI-compatible model API (DeepSeek by default). She runs in one small container.

[中文说明](README_CN.md)

## What she does

- She answers when a member speaks to her. She can also speak when no member mentions her.
- She controls her pace. Before she replies, she waits until members stop their messages. After she speaks without a mention, she waits before she does it again. The wait is `INTERJECT_COOLDOWN` divided by `INTERJECT_PACE` (27 seconds with the defaults), and it increases each time.
- If members send `CHAT_VELOCITY_BURST` or more messages (default 6) in 60 seconds, she does not speak without a mention. She continues to answer when a member speaks to her.
- She keeps long-term memories and a short impression of each member. When a memory is about the topic of the chat, she uses it in her reply. Recall searches the full history with keyword, full-text and optional embedding search.
- She makes a loose plan and a mood curve for each day. Both change how she speaks. At night she sleeps.
- How members speak to her changes her mood and how close she feels to them. She can be warm, teasing or hurt, and the feeling stays in her replies for 30 minutes.
- If a member sincerely wants to know, she tells the member that she is an AI.
- She can start a conversation in a quiet group. Each group can pause this in `/panel`.
- `/forgetme` stops her personal notes about you, and hides the memories that came from your messages and what you told her about stickers. `/rank` and the weekly report do not list you. In the first 10 minutes, you can cancel it. `/rememberme` starts the notes again.
- She can look at photos and at static stickers. If you tell her what a sticker shows, she keeps it. She can collect the stickers of a group and use them. She can give a summary of a link.
- She speaks English, Simplified Chinese, Traditional Chinese and Japanese. `BOT_LOCALE` sets the default language. A chat can change its own language with `/lang`.

## Commands

An owner is a Telegram user in `OWNER_IDS`: a person who runs this bot.

| Command | Who | What it does |
|---|---|---|
| `/panel` | Owner | Settings: tone, pacing, proactive messages, feelings, maintenance |
| `/whoami` | All members | Your profile and Nami's impression of you |
| `/help` | All members | What she can do |
| `/forgetme` | All members | Stop personal notes and hide memories sourced from you (you can cancel it in 10 minutes) |
| `/rememberme` | All members | Turn personal notes back on |
| `/world` | Owner, in a private chat | With `WORLD_ENABLED=true`: the map of her world of blocks and the view around her, with the day, the hour, the weather, her place, her goal, her wishes, her last note and the number of visits today |

`/help` and `/panel` show the other commands, for example games, stats and `/status`.

## Install and start

You must have Docker with the `docker compose` command, a bot token from [@BotFather](https://t.me/BotFather), and an API key for an OpenAI-compatible model. Run the commands as root or with `sudo`: a normal user cannot write to `/opt`, and `deploy.sh` changes the owner of `./data` with `chown`. From the second run, `deploy.sh` makes a backup of `data/bot.db` with `ops/backup_db.py`, so the host also needs `python3`.

`deploy.sh` downloads the published image from `ghcr.io` (for amd64 and arm64). The bot needs `api.telegram.org` and the address of your model. A start with no Docker needs PyPI.

If the host reaches the internet only through an HTTP proxy, set `HTTPS_PROXY=http://<host>:<port>` in `.env`. The bot then sends its Telegram and model requests through that proxy. Put the names of local services (for example `searxng`) in `NO_PROXY`.

The download of the image does not use the proxy of `.env`. It needs the proxy in the Docker daemon. On Linux, see "Configure the daemon to use a proxy" in the Docker documentation.

- The bot uses each proxy variable that its container has. Docker also gives the container the proxy of the Docker client configuration (`~/.docker/config.json`).
- For Telegram, the bot reads only `HTTPS_PROXY` and `HTTP_PROXY` with an `http://` address. It does not use `ALL_PROXY`, a `https://` proxy address or a SOCKS proxy.
- These requests do not use the proxy: the embedding service (`EMBEDDING_BASE_URL`), the speech services (`STT_BASE_URL`, `TTS_BASE_URL`), web search (`SEARXNG_BASE_URL`) and the link previews.

```bash
git clone https://github.com/YukieMiona/nami.git /opt/nami
cd /opt/nami
cp .env.example .env && chmod 600 .env
# Edit .env: the 3 settings in the REQUIRED block (TG_BOT_TOKEN, LLM_API_KEY, ALLOWED_CHAT_IDS=*),
# and BOT_LOCALE. The bot does not start if one of the 3 is empty or is still an example value.
bash deploy.sh
```

The backup and watchdog scripts in `ops/` use `/opt/nami` as the code location. If you clone the code to that path, the scripts operate without changes. `deploy.sh` gets the image, corrects the owner of `./data` (the container runs as uid 10001) and starts the service. To update, run `git pull`, then `bash deploy.sh` again. Your data stays in `./data`.

`NAMI_IMAGE` in `.env` selects a different image: `ghcr.io/yukiemiona/nami:edge` follows `main`, and a version (for example `:0.1.0`) does not change. The default is `:latest`, the newest release.

### Windows with Docker Desktop

This path was tested one time, with Docker Desktop 4.101.0. `deploy.sh` needs bash, so use `docker compose` in PowerShell:

```powershell
git clone https://github.com/YukieMiona/nami.git
cd nami
Copy-Item .env.example .env
# Edit .env: the 3 settings in the REQUIRED block, and BOT_LOCALE. Save the file as UTF-8.
docker compose up -d
docker compose ps
```

Run `docker compose ps` again until the status of `nami` shows `(healthy)`. To update, run `docker compose pull`, then `docker compose up -d`.

`docker compose` is not the same as `deploy.sh`:

- It does not wait for the health check.
- It does not start the previous image when the new image fails.
- It makes no backup of `data/bot.db`.

If the status shows `Restarting` or `Exited`, read the log with `docker compose logs --tail 50 nami`. Correct `.env`, then run `docker compose up -d` again.

If you use a proxy, set it in Docker Desktop (Settings > Resources > Proxies). For a build, set it also in the PowerShell that runs `docker compose` (`$env:HTTPS_PROXY = "http://127.0.0.1:<port>"`). The container cannot reach 127.0.0.1 of the Windows host. For a proxy on 127.0.0.1 of the Windows host, set `HTTPS_PROXY=http://host.docker.internal:<port>` in `.env`.

### Build the image yourself

The published image has the code, the prompts and the texts of this repository. If you change one of them, build your own image in one of two ways.

With GitHub Actions, your host builds nothing:

1. Fork this repository, and turn on the workflows in the tab **Actions** of the fork.
2. Push your change to `main` of the fork. The workflow **Image** builds `ghcr.io/<your name>/nami:edge`.
3. The new package is private. In its settings, change the visibility to public, or run `docker login ghcr.io` on the host as the user that runs `deploy.sh`. The password is a personal access token (classic) with the scope `read:packages`.
4. Set `NAMI_IMAGE=ghcr.io/<your name>/nami:edge` in `.env`. Write your name in lower case.
5. Run `bash deploy.sh` (Windows: `docker compose pull`, then `docker compose up -d`).

On your host, run `bash deploy.sh --build` (Windows: `docker compose up -d --build`). Use `--build` for each later update too: `bash deploy.sh` alone gets the published image, which does not have your changes. The first build also builds the control app. It takes about 13 minutes with 4 CPU cores and needs about 3 GB of free memory. A later build with no change in `web-miuix/` uses the cache of Docker. The build downloads from these servers:

- Docker Hub, PyPI and GitHub;
- the package servers of Debian and Ubuntu;
- `services.gradle.org`, the Gradle plugin portal, Maven Central and the Maven repository of Google;
- `hyperos.mi.com` (a font).

Behind a proxy, a build needs the proxy in two locations:

1. In the Docker daemon, as for a download.
2. In the shell that runs `deploy.sh` or `docker compose`, because the build client gets the Docker Hub token itself. For example: `sudo HTTPS_PROXY=http://<host>:<port> bash deploy.sh --build`.

If only the daemon has the proxy, each lookup of a base image waits about 125 seconds. Then the lookup fails, or the build uses a local copy of the image.

### Turn off privacy mode

If privacy mode is on, she sees only the messages that mention her.

1. In @BotFather, send `/setprivacy`.
2. Select your bot.
3. Select **Disable**.

If privacy mode stays on, the log tells you at startup. Telegram applies a change of this setting only to groups that the bot joins after the change. If the bot is already in a group, remove it and add it again.

### Add the bot to a group and get the IDs

You do not know the chat ID and your user ID before the first start. Get them in this order.

1. Start the bot with `ALLOWED_CHAT_IDS=*` in `.env` (any group). A private chat is not open yet: she ignores a private chat from a user who is not in `OWNER_IDS`.
2. In Telegram, add the bot to your group.
3. In the group, send `/id`. She replies with two lines: `chat_id=<number>` and `user_id=<number>`. The group ID has a minus sign (for example `-100123456789`). The user ID is yours, the member who sent the command.
4. In `.env`, put the `chat_id` into `ALLOWED_CHAT_IDS` (comma-separated for more than one group) and your `user_id` into `OWNER_IDS`.
5. Run `bash deploy.sh` again to restart the bot with the new values.

After step 5, only the groups in `ALLOWED_CHAT_IDS` get answers, and you can use `/panel` and a private chat with her. If a chat does not get an answer, the log has the line `Ignoring group <id>` or `Ignoring private chat <id>` with the ID that you must add.

If the token is wrong, the start ends with the line `TG_BOT_TOKEN was refused by Telegram; get a token from @BotFather` and exit code 2. A setting that is missing, or that is still an example value, gives a `Configuration error` line and exit code 2. When the new image exits with code 2, `deploy.sh` shows the last 50 log lines and exits with code 2:

- If a previous image is available, `deploy.sh` starts the previous image again. If the previous image also exits with code 2, `deploy.sh` stops the container.
- If no previous image is available (the first install), `deploy.sh` stops the container.

Correct `.env` and run `bash deploy.sh` again. If you installed the watchdog cron job (`ops/install_watchdog.sh`), it can start a stopped container again, within its limit of restarts in one hour.

### Check the start

The start log has one line `Features on=... off=...` that lists which optional features run (for example `web_search`, `speech_to_text`, `embeddings`, `world`). A setting that has a wrong number is not used, and the log has a line `Setting ignored name=<NAME>` with the default that she uses.

At each start, she sets her Telegram display name to the name of `BOT_LOCALE`, if the name is different: `Nami` for `en` and `ja`, `小鲸` for `zh`, `小鯨` for `zh-tw` (`bot_name_fallback` in `locales/<locale>.json`). She also sets her bio and her short bio (`BOT_DESCRIPTIONS` and `BOT_SHORT_DESCRIPTIONS` in `app/main.py`). So a name or a bio that you set in @BotFather changes back at the next start. If Telegram refuses the change, the log has the line `Bot name not set` or `Bot description not set`.

When messages reach her, the log has one line for each batch that she takes: `Batch taken chat=<id> turns=<count> messages=<message IDs> direct=<True or False>`. `direct=True` means that a member called her or replied to her.

## What works without the optional services

The bot runs with none of these services. Each service adds one feature, and each feature stays off until you set its setting. Each service has its own folder in `ops/` with a build and run guide.

| Feature | Setting that turns it on | Service folder | Memory limit of the service |
|---|---|---|---|
| Web search (`web_search` tool) and the hobby job | `TOOLS_ENABLED=true` and `SEARXNG_BASE_URL` (the hobby job: `HOBBY_ENABLED=true` and `SEARXNG_BASE_URL`) | `ops/searxng` | 300 MB (`mem_limit` in its README; it used 157 MB in a test) |
| Speech to text for voice notes | `STT_BASE_URL` (and `STT_MODEL`) | `ops/sensevoice` (CPU, small) or `ops/faster_whisper` | 640 MB for `ops/sensevoice`; `ops/faster_whisper`: not measured (its compose file has no limit) |
| Embedding search in memory recall | `MEMORY_VECTOR_ENABLED=true` and `EMBEDDING_BASE_URL` | `ops/qwen-embed` | 700 MB |

Without a service, the feature stays off, and the rest of the bot is not affected. Recall uses keyword and full-text search. Voice notes are not transcribed. She has no web search. The `STT_*` settings can also point to a hosted API instead of a service in `ops/`.

## Without Docker

You need Python 3.12 (the version of the `Dockerfile`) and `python3-venv`. These commands run the bot from the clone. They use the same install command as the `Dockerfile`.

1. Copy `.env.example` to `.env`.
2. In `.env`, set the 3 settings in the REQUIRED block.
3. In `.env`, set `DATA_DIR=./data` and `LOG_DIR=./data/logs`. A normal user cannot write to `/data`, the value of `.env.example`.
4. Run the commands for your system.

Linux and macOS:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt -c constraints.txt
python -m app.main
```

Windows (PowerShell):

```powershell
py -3.12 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt -c constraints.txt
python -m app.main
```

If PowerShell does not run `Activate.ps1`, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` one time. Save `.env` as UTF-8. If `.env` is not UTF-8 text (for example a file from `Out-File` of PowerShell 5.1), the start ends with a `Configuration error` line. On Windows, `data/provider_keys.json` has the access rights of its folder: the mode 600 applies only on Linux and macOS.

The bot reads `.env` in the folder where it starts. A variable of the environment wins over the same setting in `.env`. In a double-quoted value, Docker Compose also expands `\n` and `${VAR}`. The bot does not expand them. The bot makes `./data` when it starts.

The host needs ffmpeg only for these features: the frames of animated or video stickers, GIFs and video clips that she looks at (`app/media.py`), and the video of a linked page (`WATCH_LINKS_ENABLED=true`, off by default; `app/watch.py`). Without ffmpeg, the bot starts and runs. For a sticker animation she then uses the thumbnail. The log has the line `ffmpeg not found; animations fall back to the thumbnail` at the first animation that she looks at. The start has no such line. A linked video gives the line `Link watch unavailable`.

The Docker image installs ffmpeg by default. To leave it out, build with `docker compose build --build-arg WITH_FFMPEG=0` (or `docker build --build-arg WITH_FFMPEG=0 .`), then start it with `docker compose up -d`. The image is then about 448 MB smaller (measured: the ffmpeg layer is 448 MB). The image with ffmpeg and adb is about 960 MB (measured on 2026-12-06).

## Change the persona

| What | Where |
|---|---|
| The names she answers to | `BOT_NAMES` (comma-separated). Empty: her Telegram display name only. |
| How her avatar looks | `SELF_LOOK`. Empty: the default text of the code (a whale girl, in English). Write it in the language of `BOT_LOCALE`. |
| The language of the persona and the replies | `BOT_LOCALE`: `en`, `zh`, `zh-tw` or `ja` |
| The base temperament | `PERSONA_TONE`: `normal`, `mild` or `savage`. It selects `traits_normal.txt`, `traits_mild.txt` or `traits_savage.txt`. |
| Her character text | `prompts/<locale>/core_persona.txt` and `prompts/<locale>/traits_<tone>.txt` for each locale (`en`, `zh`, `zh-tw`, `ja`) |
| Tasks that only the model reads (memory, summaries, plans, pictures, her world) | `prompts/en/*.txt`: `memory_extract`, `memory_profile`, `summaries`, `planner_day`, `planner_mood`, `planner_week`, `media_pick`, `media_tag`, `media_vision`, `world_note`, `world_visit`. A locale without the file uses the English file (`app/prompt_files.py`). |

The `Dockerfile` copies `prompts/` into the image (`COPY prompts ./prompts`), and `app/prompt_files.py` reads the folder `prompts/` of the code (`/app/prompts` in the container) once for each process. It has no setting for a different folder. So a change of a prompt file reaches the running container in one of two ways:

- Build and restart: see [Build the image yourself](#build-the-image-yourself).
- Mount the folder and restart: add `- ./prompts:/app/prompts:ro` under `volumes:` of the service in `docker-compose.yml`, run `docker compose up -d`, then after each edit run `docker compose restart nami`. The files must be readable by uid 10001.

A change of `BOT_NAMES`, `SELF_LOOK`, `BOT_LOCALE` or `PERSONA_TONE` needs only a restart. Keep the placeholders of the files (for example `{name}` in `core_persona.txt`).

## Configuration

All settings are in `.env`. [`.env.example`](.env.example) gives each setting with its default. This table shows the settings that you usually change:

| Setting | Default | Function |
|---|---|---|
| `TG_BOT_TOKEN` | necessary | Bot token from @BotFather |
| `LLM_API_KEY` | necessary | Key for the model API |
| `LLM_BASE_URL`, `LLM_MODEL` | DeepSeek | Any OpenAI-compatible endpoint and model |
| `LLM_API_KEY_REPLY`, `LLM_API_KEY_VISION`, `LLM_API_KEY_BACKGROUND`, `LLM_API_KEY_WORLD` | empty | A key for one use of the primary model. If the variable is empty, the bot uses `LLM_API_KEY`. `REPLY`: what she says to people. `VISION`: image descriptions. `BACKGROUND`: memory, profile, summary, plan, hobby and diary. `WORLD`: her world. If the endpoint refuses the key of a group with HTTP 401 or 403, the bot sends that request again with `LLM_API_KEY`. The base URL, the model and the fallback do not change. The fallback never gets these keys. A use with its own key has its own cooldown of the primary: failures or a refusal (HTTP 429) of that key do not send the uses of the other keys to the fallback. |
| `LLM_FALLBACK_BASE_URL`, `LLM_FALLBACK_MODEL`, `LLM_FALLBACK_API_KEY` | empty | A second model. Each request goes to the primary model first. If the primary gives no answer or an error, the fallback answers that request. The fallback does not describe images. If a reply can go to a next model (the fallback, or the reply model with `REPLY_MODEL_ORDER=second`), the request to the primary has the headers `X-Request-Deadline-Ms: 16000` and `X-Priority: interactive`. If the primary refuses it with HTTP 503 and the code `deadline_unreachable`, the next model gets the reply at once. |
| `LLM_PRIMARY_WAIT` | the value of `LLM_TIMEOUT` (`60`) | With a fallback: the seconds (3 to `LLM_TIMEOUT`) that a streamed reply from the primary has to give its first text. After this time, the fallback gets the request. A call that is not streamed has one full attempt (`LLM_TIMEOUT`). After a timeout, the request does not go to the primary again. After a network error in less than 1 second, the request goes to the primary one more time. If a primary call got no answer less than 300 seconds ago, an image description has this time in all. |
| `LLM_IMAGE_TIMEOUT` | `60` | The seconds that one attempt of a request with an image can take: a photo, a sticker, a video, or the colour probe. A text request keeps `LLM_TIMEOUT`. The total time of an image request is `LLM_TOTAL_TIMEOUT`, or `LLM_IMAGE_TIMEOUT` if it is more. A range of 5 to 300 seconds is valid. With the defaults, an image request can take 60 seconds. |
| `LLM_FALLBACK_COOLDOWN` | `0` | The seconds in which the requests go to the fallback first, after a fallback answer or after 3 primary failures in a row. With `0`, each request goes to the primary first. |
| `REPLY_PROVIDER` | empty | The model of the direct replies (a member calls her or replies to her). If it is empty, the primary model answers them. With `anthropic`, the Anthropic Messages API answers each direct reply first: the chat text of each direct reply (the prompt, the history and the new message) goes to Anthropic. Joins and all other uses keep the primary model, unless `REPLY_MODEL_FOR` is `all`. If Anthropic gives an error, no answer in `LLM_TIMEOUT` seconds, or a refusal, the primary model answers that reply, then the fallback. |
| `REPLY_MODEL_FOR` | `direct` | What the reply model writes. `direct`: the direct replies only. `all`: also the replies where she joins a chat and the messages that she starts herself. With `all`, the recent lines of a chat go to the provider of `REPLY_PROVIDER` also when no member called her. |
| `REPLY_MODEL_ORDER` | `first` | The order of the reply model and the primary model, for the messages of `REPLY_MODEL_FOR`. `first`: the reply model writes, and the primary model answers when the reply model fails. `second`: the primary model writes, and the reply model answers only when the primary model fails or is in its cooldown after a refusal; the fallback model comes after the reply model. With `second`, chat text goes to the provider of the reply model only for those requests. With no `REPLY_PROVIDER`, `second` has no effect. |
| `WORLD_MODEL_PROVIDER` | empty | The model of her world visits. If it is empty, the primary model answers them. With `anthropic`, the reply model (`REPLY_MODEL`) answers each call of a visit first, with its tool calls: the world text of the visit (her room, her notes) goes to Anthropic. If Anthropic gives an error, the primary model answers that call, then the fallback. After an error or when no time is left, the next calls skip Anthropic for 60 seconds. Direct replies do not use it: they follow `REPLY_PROVIDER`. It needs `ANTHROPIC_API_KEY`. |
| `MODEL_PROVIDERS` | empty | More model endpoints, as a JSON list. Each entry has `name`, `format` (`openai-chat`, `openai-responses`, `anthropic-messages` or `gemini-generate`), `base_url`, and `key_env`: the name of the environment variable that holds its key. The name must end with `_API_KEY`. `gemini-generate` is the native Gemini API (base URL `https://generativelanguage.googleapis.com/v1beta`): `llm_calls` then records the cached tokens and the thinking tokens of Gemini. The effort of an entry is the thinking level of Gemini (`xhigh` and `max` are `high`; `none` sends no level). The key is in no setting, no log line and no answer of the control app. The names `primary` (`LLM_*`), `fallback` (`LLM_FALLBACK_*`) and `anthropic` (`ANTHROPIC_API_KEY`, `REPLY_MODEL`) are the providers of the settings above. No request goes to a provider that no `MODEL_USE_*` setting names. The bot reads this setting from the environment only: `env_override.json` and the control app cannot change it, so a change of a base URL or of a key variable needs access to the host. A base URL with `http://` must have `localhost`, a loopback address or a private IP address (`10.x`, `172.16-31.x`, `192.168.x`). Each other host needs `https://`: also a host name of a local network (a compose service name such as `http://ollama:11434/v1`) and an address of `100.64.0.0/10`. An order that names a provider whose key variable is not set is refused. The owner can set the key of a provider through the control API (`POST /api/models/key/<name>`). The key goes to `data/provider_keys.json` (mode 600), and it wins over the key of the environment at once. `DELETE /api/models/key/<name>` removes it: then the key of the environment is used again. No answer shows more than the last 4 characters of a key. An entry can have `headers`: a JSON object of at most 8 extra request headers. A value has 1 to 200 visible ASCII characters. The names `authorization`, `proxy-authorization`, `x-api-key`, `x-goog-api-key`, `host`, `content-type`, `content-length`, `cookie` and `transfer-encoding` are refused. `{session}` in a value is one random ID for each process. A host on `opencode.ai` gets `x-opencode-session` with that ID when `headers` does not set it. The owner can add, change and remove more providers through the control API: `GET /api/models/presets`, `POST /api/models/provider/<name>` (`preset`, `format`, `base_url`, `headers`, `key`; each field is optional) and `DELETE /api/models/provider/<name>`. The bot keeps them in `env_override.json` as `MODEL_PROVIDERS_APP`, with no `key_env`, and their keys in `data/provider_keys.json`. A change is live. The bot does not read `MODEL_PROVIDERS_APP` from the environment. A provider of `MODEL_PROVIDERS` wins over a provider of the control app with the same name, and the control app cannot change or remove it. A removal is refused while a `MODEL_USE_*` order names the provider, and it also removes the stored key. A stored key is bound to the host of the base URL of its provider when it is stored. The bot uses it only while the provider has that host. If the base URL of a provider moves to another host, the provider has no key until the owner gives a new one. A key of an older version has no host: the bot binds it to the host of now at the next start. `GET /api/models/presets` also gives `keys_url` (the page that makes a key) and `docs_url` of each preset. |
| `MODEL_USE_REPLY`, `MODEL_USE_BACKGROUND`, `MODEL_USE_WORLD`, `MODEL_USE_VISION` | empty | The models of one use in their order, as a JSON list: `[{"provider":"openai","model":"gpt-5"},{"provider":"primary"},{"provider":"fallback"}]`. The uses are her replies, the work that no person waits for, her world visits, and the image descriptions. If a setting is empty, the use has the order of the settings above (`REPLY_PROVIDER`, `REPLY_MODEL_ORDER`, `WORLD_MODEL_PROVIDER`, `WORLD_MODEL_ORDER`). A model before `primary` answers first, one time. A model after `primary` answers when the primary model fails or is in its cooldown. The fallback answers only when the list names it, as the last entry. A model name at `primary` or `fallback` selects another model of that endpoint for this use. An entry of a provider can have `"effort"` (`none`, `low`, `medium`, `high`, `xhigh`, `max`): the OpenAI formats send it as the reasoning effort, and with no `effort` they send none. A model that thinks bills its thinking as output, so `low` costs less. If the list has no `primary`, only its models answer; the list of the replies must have `primary`. When `MODEL_USE_REPLY` is set, `REPLY_PROVIDER` and `REPLY_MODEL_ORDER` have no effect (`MODEL_USE_WORLD`: `WORLD_MODEL_PROVIDER` and `WORLD_MODEL_ORDER`), and one WARN line tells it. The chat text of a use goes to each provider that answers it. A change in the control app is in effect at once. |
| `WORLD_MODEL_ORDER` | `first` | The order of the world model and the primary model, for the calls of a visit, with `WORLD_MODEL_PROVIDER=anthropic`. `first`: the world model answers each call, and the primary model answers when the world model fails. `second`: the primary model answers, and the world model answers only when the primary model fails or is in its cooldown; the fallback model comes after the world model. `REPLY_MODEL_ORDER` does not change the visits, and `WORLD_MODEL_ORDER` does not change the replies. |
| `REPLY_MODEL`, `REPLY_EFFORT`, `ANTHROPIC_API_KEY` | `claude-haiku-5-5`, `low`, empty | The model, the effort (`low`, `medium`, `high`, `xhigh` or `max`) and the key for `REPLY_PROVIDER=anthropic`. The key is necessary with `REPLY_PROVIDER=anthropic`. |
| `ANTHROPIC_WORKSPACE_ID` | empty | The workspace ID (`wrkspc_...`) for a key that is not scoped to a workspace. If it is set, each request to Anthropic has the header `anthropic-workspace-id`. |
| `JEV_API_KEY` | Empty | If set, the last 8 group chat lines go to TypeSafe (Jev) after her replies, and before an unprompted turn with an active hint. Private chats are not sent, with two exceptions: the repeat check below, and with `PROACTIVE_DM_FOLLOW_UP`, the end of an owner's private chat and her follow-up draft go to Jev for the closure and plan checks. Names, handles, emails, links and muted names are replaced. Her own words, photo descriptions and the words of `/forgetme` members are withheld. Other member text is sent as written. Two more group-only checks send her own text: a draft reply on an unprompted turn, and a new private note. The repeat check sends her own text in a group and in an owner's private chat: a bubble of her reply that shares the topic of one of her lines of the last 10 minutes, and that line. The note check sends two of her private notes about one member, in a group and in an owner's private chat, when the two notes share a topic word: after she says one note, or before she keeps a new one. In the notes, the names of the members of the chat are replaced too. In her own text, handles, emails, links, muted names and the names of `/forgetme` members are replaced; other names are sent as written. Each text goes to the address of `JEV_BASE_URL` with only these replacements; before you set a key, make sure that this service can read the chats. With a key, Jev also reads those lines before some unprompted turns: an open chat raises her local odds, and a closed one ends the turn. The odds keep the hour and `/panel` pacing. If Jev fails, the local odds stand. |
| `OWNER_IDS` | empty | Telegram user IDs that can use `/panel` and get alerts |
| `PANEL_PORT` | `0` | The local port of the control app: a JSON API and its page (a Telegram Mini App). `0`: no server. Each API request must have the `initData` of a Telegram Mini App, signed by Telegram for this bot, not older than 1 hour, from a user in `OWNER_IDS`. The API changes the settings of "All settings" in `/panel`, and an owner can ask for a restart of the bot. The tab "Chats" lists the allowed groups and the private chat of the owner; for each chat, the owner can change the tone, the chance that she joins a talk, the pause of her own messages, and the language. The app is the miuix app of `web-miuix/` (Kotlin/Wasm), which the `Dockerfile` builds into the image. `/` goes to `/m/`, the files of the app. These files, the notices (`/texts.json`) and `/ui.json` have no data and need no `initData`. The WebView of the client must have WebAssembly GC; on a client without it, the loading screen shows a notice. The language choice of the page does not change the language of a chat. The page Models (first row of the tab Settings) changes the order of each `MODEL_USE_*` setting, with the providers of `MODEL_PROVIDERS` (it cannot change them); for each provider it shows the name of the variable of its key and if that variable is set, never a key. |
| `PANEL_HOST` | `127.0.0.1` | The address that the API listens on. In a container, set `0.0.0.0` and do not publish the port |
| `PANEL_URL` | empty | The public HTTPS address that leads to `PANEL_PORT` (a Cloudflare Tunnel, a reverse proxy, or Tailscale). It must start with `https://` and be the root of a host name, with no path. When the server runs, the first page of `/panel` has a button that opens the app, and the private chat of each owner (`OWNER_IDS`) gets a menu button "Panel" that opens it (the menu button is set at each start) |
| `ALLOWED_CHAT_IDS` | empty | Groups where she can operate. If it is empty, she operates in no group. If it is `*`, she operates in all groups. |
| `BOT_LOCALE` | `en` | `en`, `zh`, `zh-tw` or `ja` |
| `BOT_NAMES` | empty | Names she answers to, comma-separated, besides her Telegram display name |
| `SELF_LOOK` | empty | How her avatar looks, so she can talk about it. Empty: the code default (a whale girl, in English). |
| `TZ_OFFSET` | `8.0` | Hours from UTC for her day and night (UTC+8 with the default) |
| `PERSONA_TONE` | `normal` | Default temperament |
| `INTERJECT_PROBABILITY` | `0.25` | How frequently she speaks without a mention. With a value above 0, she also answers one good night to the group in each night |
| `PROACTIVE_ENABLED` | `false` | If `true`, she can start conversations |
| `COST_GATE`, `COST_BUDGET_DAILY` | `shadow`, `5.0` | Spend limit for each day in CNY: `off`, `shadow` (log and alert) or `on`. With `on`, replies, paid speech-to-text, her own messages, world visits and phone turns stop at the limit. Memory, summary, planner, hobby, diary and image descriptions have no budget check. |
| `COST_REPLY_RESERVE` | `0.3` | With `COST_GATE=on`: the share of `COST_BUDGET_DAILY` that only replies can use (0.0 to 0.9). Her own messages, world visits and phone turns stop at the rest. The spend of the jobs that have no budget check (memory, summary, planner, hobby, diary, image descriptions) cannot stop a reply, and these jobs continue after the budget. Thus the spend of a day can go above `COST_BUDGET_DAILY` by the spend of these jobs, plus one model call of a reply and one model call of a job that stops at the rest. |
| `MEMORY_VECTOR_ENABLED` | `false` | Add embedding search to memory recall (`EMBEDDING_*` is necessary) |
| `WORLD_ENABLED` | `false` | If `true`, she visits her own world of blocks in her waking hours. With the defaults: at most 24 visits in a day (`WORLD_VISITS_PER_DAY`, 1 to 48), at least 20 minutes between two visits (`WORLD_GAP_MINUTES`, 10 to 720), and at most 12 actions in a visit (`WORLD_STEPS_PER_VISIT`, 1 to 20). The file is `world.json` in `WORLD_DIR` (empty: `<DATA_DIR>/world`). A visit reads no chat text. The prompt of a visit and the prompt of its note have her clock, her mood, and the kind and the age of her last 2 activities that are not visits (from the `activities` table; not the text of a web page). In a reply in each chat, she can call the tool `world_look`: it reads the file and does not change it, and gives where she is in her world, what is near, her goal, her wishes and her last 3 notes. The prompt of each reply also has one line that tells where she is in her world. The prompt of a reply to an owner in a private chat also has her goal and her 2 newest wishes. These lines come from a summary that the world job keeps in memory: a reply does not read the file for them. If `ROOM_ENABLED` is also `true`, her room (`room.json` in `ROOM_DIR`) is the inside of her home in the world. In a visit, she can go into her home and put things in her room, move them and take them out. A visit shows only the kind of a thing that she put in during a reply. |
| `PHONE_ENABLED` | `false` | If `true` and `PHONE_ADB_SERIAL` is set, the code can run a turn on her own Android phone through ADB and the Portal app. No job starts a turn in this version. A turn has at most 12 actions with the defaults (`PHONE_STEPS`, 1 to 30) and stops after 300 seconds. Her tools are `look`, `tap` (an element by its number), `type`, `swipe`, `key` (HOME, BACK, APP_SWITCH, ENTER, DEL, WAKEUP) and `done`. The packages of `PHONE_BLOCKED_PACKAGES` (empty: the root manager, the proxy app, Tailscale, the Portal app, the package installers, the system updater, all of Settings, and the notification shade with quick settings) are blocked, and so are the reset, developer, accounts and accessibility pages of Settings when the list does not have Settings. A tap on their label is refused, and after each action a blocked screen in front gets BACK and HOME. A swipe down from the top 15 % of the screen is refused. |

## Architecture

```
Telegram ──► handlers ──► decide ──► compose ──► model ──► stream back
                │           (reply?)    (memories, profile,
                ▼                        schedule, mood)
             SQLite ◄── background: memory extraction, summaries,
                         planner, proactive messages, backups
```

| Path | Role |
|---|---|
| `app/handlers/` | Telegram routers and the message pipeline (`core.py`), prompt assembly (`compose.py`), streaming (`stream.py`), `/panel` |
| `app/decide.py` | If and when she replies |
| `app/persona.py`, `prompts/`, `locales/` | Persona, prompts, and UI text in four languages |
| `app/memory.py`, `app/db/` | Memory extraction and recall; all SQLite access goes through `Store` |
| `app/planner.py`, `app/feelings.py` | Schedule and mood for each day, and feelings |
| `app/proactive.py` | Starting conversations |
| `app/llm.py` | Model client with streaming and retries |
| `ops/` | Backups, a restore with safety checks, and a host watchdog |

## Tests and static checks

Python 3.12.

```bash
pip install -r requirements.txt -r requirements-dev.txt
ruff check .
python tests/run_all.py -j 1          # all 25 suites
python tests/run_all.py -k memory     # one suite
```

The suites run offline. A guard stops network access, the `.env` file with your secrets, and production databases.

aiogram is necessary for 15 of the 25 suites, and the media suites use ffmpeg. To run all suites, use a container with the versions in `requirements.txt` and `requirements-dev.txt`. On a machine with a small memory, keep `-j 1`. [tests/README.md](tests/README.md) gives the runner and its rules.

The `test` target of the `Dockerfile` is an image with the packages of the two requirements files, `ffmpeg`, `adb` and `git`. It has no code. To build it and run all suites with the clone mounted, run these lines in the clone:

```bash
docker build --target test -t nami-dev:local .
docker run --rm -v "$PWD:/app" -w /app nami-dev:local python tests/run_all.py -j 1
```

## Operations

- `ops/backup_db.py` makes a single-file copy of the database that is correct at one point in time.
- `ops/restore_db.py` examines a backup and restores it to a different location. It does not write over the live database.
- `ops/install_watchdog.sh` installs three cron jobs:
  - One job monitors the container heartbeat. If the heartbeat stops, the job tells the owner and starts the bot again.
  - One job runs the backup at 04:15. The installation makes the first backup.
  - One job makes a GitHub issue for each class of production error, and for each bug report that she sends with `REPORT_BUG_ENABLED`. It is off until you set `ERROR_ISSUES_REPO` in `.env`. Use a private repository. The job needs the `gh` command, signed in for root.

Install the cron jobs:

```bash
sudo bash /opt/nami/ops/install_watchdog.sh
```

The scripts use these locations: the code in `/opt/nami`, the data in `/opt/nami/data`, and the settings in `/opt/nami/.env`. If you use a different location, edit `/etc/cron.d/nami-watchdog` after the installation and give your paths to the scripts. Each script shows its options with `--help`.

`CHANGELOG.md` lists the changes of each version that a user can see. To add the merged PRs since the last tag to its "Unreleased" section, run this command in the clone:

```bash
python scripts/changelog.py --write
```

Without `--write`, the command prints the section and changes no file. Add `--since <rev>` when the repository has no tag. Then commit the file.

Before you update to a release that changes the database schema, back up `data/bot.db`. In the commit log, these releases have the text `BREAKING: schema`.

## Contributing

Read [AGENTS.md](AGENTS.md) first. It gives the rules for changes to this repo. The rules apply to persons and to coding agents. They include tests, commit style, review, and the rules that the code must obey.

## License

[MIT](LICENSE)
