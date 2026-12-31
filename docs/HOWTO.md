# How to

[中文](HOWTO_CN.md) · [Back to the start page](../README.md)

Each section does one task. The commands start in the folder of your bot (`cd ~/nami`), unless a section says something else.

- [Change a setting](#change-a-setting)
- [Behind a proxy](#behind-a-proxy)
- [Turn on more features](#turn-on-more-features)
- [Set a limit for the cost](#set-a-limit-for-the-cost)
- [Use a different model](#use-a-different-model)
- [Change her character](#change-her-character)
- [Open the control app](#open-the-control-app)
- [Talk to her in another app](#talk-to-her-in-another-app)
- [Run her on a server with the code](#run-her-on-a-server-with-the-code)
- [Back up, restore, and restart after a failure](#back-up-restore-and-restart-after-a-failure)
- [Choose a version](#choose-a-version)
- [Build your own image](#build-your-own-image)
- [Run without Docker](#run-without-docker)
- [Read the start log](#read-the-start-log)

## Change a setting

1. Open the file `.env` in a text editor. [`.env.example`](../.env.example) gives each setting with its default.
2. Change the line of the setting, or add it. If the value has a `$`, a `#`, a space or a quote, put it in single quotes. Save the file as UTF-8.
3. Run `docker compose up -d`.

`/panel` changes the usual settings in Telegram, with no file. A setting that you changed in `/panel` or in the control app wins over `.env`: it is in `data/env_override.json`. If you run the setup again and give a new answer, that answer wins.

An owner can add her to a group with a personal Telegram account. Turn off “Remain Anonymous” first. For a new supergroup, she waits 2 seconds for an upgrade notice. To end this permission, remove her from the group. It also ends at a restart without that owner in `OWNER_IDS`. A temporary `*` keeps existing grants and creates none.

If you set `PROACTIVE_CHAT_IDS`, include at least one group from `ALLOWED_CHAT_IDS`. Startup checks the overlap before it loads automatic grants.

To remove a group of `ALLOWED_CHAT_IDS`, or an owner, delete its ID from the setting. When Telegram turns a group into a supergroup, its ID changes: she goes on in the new chat, and `.env` keeps the old ID. To remove such a group, delete its old ID.

If a number is not valid, she uses the default, and the log has a line `Setting ignored name=<NAME>`.

## Follow summer time

At the clock question in setup, enter an IANA time zone such as `Europe/Berlin` instead of the current time.
For an existing installation, open the control app and select Settings, Abilities, Time zone. The field starts with the zone of your phone.
Without the control app, set `TZ_NAME=Europe/Berlin` in `.env`. Then run `docker compose up -d`: a restart alone does not read `.env` again.
To keep a fixed offset, leave `TZ_NAME` empty. The log clock is separate.

Saved reminders keep their original instants. If the clock skips a new reminder time, the reminder uses the first valid time after the jump.
If a time occurs twice, the first occurrence within the reminder limits applies.

## Behind a proxy

There are two kinds of connection, and each one needs the proxy in a different location.

**The image.** Docker downloads it, so give the proxy to Docker:

- Windows and Mac: Docker Desktop, **Settings**, **Resources**, **Proxies**.
- Linux: [the proxy of the Docker daemon](https://docs.docker.com/engine/daemon/proxy/).

**Telegram and the model.** The bot connects to them. If the setup cannot reach Telegram, it asks for the port of your proxy program and writes the setting. To write it yourself, use this line in `.env`:

- a proxy program on the same Windows or Mac computer: `HTTPS_PROXY=http://host.docker.internal:<port>`. A container cannot reach `127.0.0.1` of the computer.
- a proxy program on the same Linux computer: `HTTPS_PROXY=http://172.17.0.1:<port>`. The program must also accept other computers (in Clash: **Allow LAN**).
- a proxy on another host: `HTTPS_PROXY=http://<host>:<port>`

For Telegram, the address must start with `http://`. A SOCKS proxy or `ALL_PROXY` does not work for it. Put the names of local services, for example `searxng`, in `NO_PROXY`. These requests do not use the proxy: embeddings, speech, web search with SearXNG and link previews.

## Turn on more features

These features are off after the setup. To turn one on, add its line to `.env` and run `docker compose up -d`. The comments in [`.env.example`](../.env.example) tell what each one does and what it costs.

| She can | Setting |
|---|---|
| write first when a group is quiet | `PROACTIVE_ENABLED=true` |
| search the chat, and read web pages with web search | `TOOLS_ENABLED=true` |
| remember to come back to a thing later | `REMINDERS_ENABLED=true` |
| keep a diary | `DIARY_ENABLED=true` |
| have a room, and a world of blocks that she visits | `ROOM_ENABLED=true`, `WORLD_ENABLED=true` |
| read the text of a post on X | `TWEET_TEXT_ENABLED=true` |
| watch the start of a shared Bilibili video | `WATCH_LINKS_ENABLED=true` |
| read something on the web in her free time | `HOBBY_ENABLED=true` and web search |

Some features need a second service. Each folder has a guide.

| Feature | Setting | Service | Memory limit |
|---|---|---|---|
| Web search | `SEARXNG_BASE_URL` | [ops/searxng](../ops/searxng/README.md) | 300 MB |
| Understand voice messages | `STT_BASE_URL`, `STT_MODEL` | [ops/sensevoice](../ops/sensevoice/README.md), [ops/faster_whisper](../ops/faster_whisper/README.md) for a second computer, or a hosted API | 640 MB for sensevoice |
| Find memories by meaning | `MEMORY_VECTOR_ENABLED=true`, `EMBEDDING_BASE_URL` | [ops/qwen-embed](../ops/qwen-embed/README.md) | 700 MB |
| Answer with a voice message, in Japanese | `VOICE_REPLY_ENABLED=true`, `TTS_JA_BASE_URL` | an API with `/v1/audio/speech` that gives Opus or WAV | not measured |
| A different voice for `/say` | `TTS_BASE_URL` | an API with `/v1/audio/speech`. Empty: the Edge voices of Microsoft. | not measured |

Without a service, only its feature is off.

Members and owners can use `/say`. If the text contains a name in `MUTED_NAMES`, she sends a notice instead of a voice message.
A refused request uses no speech service and does not count toward the daily limit.

## Set a limit for the cost

She counts the cost of each day in CNY. The limit is 5 CNY. With the defaults, she continues at the limit and only tells you. To stop at the limit, set:

```
COST_BUDGET_DAILY=5.0
COST_GATE=on
```

Then her answers and the speech to text stop at the limit until the next day. Her own messages, her visits to her world and the keywords for new stickers and GIFs stop earlier, at 70% of the limit, so that the rest is for answers (`COST_REPLY_RESERVE`). Her memory, her day plan, the descriptions of pictures and her voice continue. If your model is not from DeepSeek, give its price in `COST_PRICES`. For a model that she does not know, she uses the price of DeepSeek Flash.

## Use a different model

Run the setup again (stop her first with `docker compose down`), type `n` at question 5, then `other`. The model needs an API that is compatible with OpenAI Chat Completions.

More than one model:

- `LLM_FALLBACK_BASE_URL`, `LLM_FALLBACK_MODEL` and `LLM_FALLBACK_API_KEY` give a second model. It answers when the first one gives an error or no answer.
- `REPLY_PROVIDER=anthropic` with `ANTHROPIC_API_KEY` lets a Claude model write her direct replies.
- `MODEL_PROVIDERS` and `MODEL_USE_REPLY`, `MODEL_USE_BACKGROUND`, `MODEL_USE_WORLD`, `MODEL_USE_VISION` give each kind of work its own list of models. The control app changes them on a page, and also the key of each provider, the first one too.

The chat text goes to each model that writes an answer.

## Change her character

| What | Where |
|---|---|
| The names that she answers to | `BOT_NAMES`, with commas. She always answers to her Telegram name. |
| How her picture looks, so she can talk about it | `SELF_LOOK`. Empty: a whale girl. |
| Her base temper | `PERSONA_TONE`: `normal`, `mild` or `savage`; also in `/panel` |
| Her language | `BOT_LOCALE`: `en`, `zh`, `zh-tw` or `ja`; for one chat `/lang` |
| How frequently she joins a talk | `INTERJECT_PROBABILITY`; also in `/panel` |
| Who she is | the files `prompts/<language>/core_persona.txt` and `traits_<temper>.txt` |

She sets her Telegram name and bio at each start: `Nami`, or `小鲸` in Simplified Chinese and `小鯨` in Traditional Chinese. A name that you set in @BotFather changes back.

To use your own prompt files:

1. Copy the folder [`prompts`](../prompts) of this repository into the folder of your bot, and edit the files. Keep the words in braces, for example `{name}`.
2. Make a file `docker-compose.override.yml` with this text:

   ```yaml
   services:
     nami:
       volumes:
         - ./prompts:/app/prompts:ro
   ```

3. Run `docker compose up -d`. After each later edit, run `docker compose restart nami`.

## Open the control app

The control app is a Telegram Mini App for the owner, with her status, her chats and all settings. Telegram opens it only from a public HTTPS address, so it needs a tunnel or a reverse proxy.

1. Set `PANEL_PORT=8080` (or another free port) and `PANEL_HOST=0.0.0.0`. Do not publish the port in `docker-compose.yml`.
2. Connect the tunnel (Cloudflare Tunnel, Tailscale or a reverse proxy) to that port on the network of the container.
3. Set `PANEL_URL=https://<your address>`, with no path.
4. Run `docker compose up -d`. `/panel` and your private chat with her then have a button for the app.

Each request must have a signature of Telegram from a user in `OWNER_IDS`. The page itself has no data.

## Talk to her in another app

An app that can use a model with the Anthropic Messages format can use her as that model. This was tried with the Companion Room of DSH Go 2.3.3 in its full mode. She has the history and the memories of your private chat there. She gets no text of a group and no tool, and she cannot see pictures. Her own first messages stay in Telegram.

1. Make a key with `openssl rand -hex 24`, and a random word with `openssl rand -hex 8`.
2. Set `COMPANION_PORT=8788` (or another free port), `COMPANION_KEY=<the key>` and `COMPANION_MARK=<the word>`.
3. In Docker, also set `COMPANION_HOST=0.0.0.0`, and publish the port on this computer only: `127.0.0.1:8788:8788`.
4. Run `docker compose up -d`. The log then has the line `Companion API started`.
5. In the app, add a model with the format Anthropic, the address `http://127.0.0.1:8788`, the key, and any model name.
6. In the app, put the random word at the start of the persona. She reads nothing else of that persona.

The port has no encryption. From another device, use a VPN such as Tailscale, or a gateway with HTTPS.

She answers only what you write. A request that the app makes by itself, for example to sort its memory or to shorten a long talk, gets the status 422. If an answer does not come, send the line again.

## Run her on a server with the code

With the code, you update her with `deploy.sh`. It makes a backup, starts the new version, and waits until it is healthy. If it is not, the previous version comes back. You need Docker, `git` and `python3`, and root rights.

```bash
git clone https://github.com/YukieMiona/nami.git /opt/nami
cd /opt/nami
docker run -it --rm -u 0 -v "$PWD:/setup" ghcr.io/yukiemiona/nami python -m app.setup
bash deploy.sh
```

To update, run `git pull`, then `bash deploy.sh`. Your data stays in `data/`.

If the new version stops with exit code 2, a setting or the token is not valid. `deploy.sh` then shows the last 50 log lines, starts the previous version if there is one, and also ends with exit code 2.

## Back up, restore, and restart after a failure

A simple backup: stop her, copy the folder, start her again. Before an update to a version with the text `BREAKING: schema` in its commit log, always make a backup.

On a server with the code, three cron jobs do the work:

```bash
sudo bash /opt/nami/ops/install_watchdog.sh
```

- One job watches her heartbeat. If the heartbeat stops while her container runs, the job tells the owner and restarts her. If you stopped her, for example to copy the folder, the job only tells you. Then start her yourself. If a start by docker failed, the job tries again, also after `docker compose stop`. To keep her down in that case, run `docker compose down`.
- One job makes a backup each day at 04:15, in `/opt/nami/backups`.
- One job makes a GitHub issue for each kind of error. It is off until you set `ERROR_ISSUES_REPO`. Use a private repository. It needs the `gh` command, signed in for root.

The jobs work only with the code in `/opt/nami`. Update `ops/` as a unit. The default layout needs no manual migration.

Check `run/backup.log` for warnings:

- If the job keeps root privileges, check access to the named directory. The data owner needs traversal access but must not control the deploy root or `000 temp`.
- If root owns `data/backups`, stop the bot. Check that it is a real directory. Give it to the data owner.
- Unreadable old files stay past the retention limit. Check them before granting the data owner read access.
- If the trash directory fills during rotation, the new backup stays valid. Free space for one more copy. If that directory is on another disk, 200 MB more must be free. The next job tries rotation again.

To restore, `python3 ops/restore_db.py --help` shows the options. Choose a separate directory writable by the data owner. The program examines the backup and writes it to a new location. It does not write over the live database.

- If a program has the target open, `--force` refuses to replace it. SQLite cannot show each open file, so stop the program first.
- Before you put the restored file in the place of `data/bot.db`, stop her. Move `bot.db`, `bot.db-wal` and `bot.db-shm` together to a different folder. An old `bot.db-wal` beside a new `bot.db` mixes the old data with the new data.

## Choose a version

`NAMI_IMAGE` in `.env` selects the image:

| Value | Version |
|---|---|
| empty | the newest release |
| `ghcr.io/yukiemiona/nami:0.1.0` | one release, with no change |
| `ghcr.io/yukiemiona/nami:edge` | the newest code of `main` |

## Build your own image

You need this only if you change the code.

**On GitHub.** Your computer builds nothing.

1. Fork this repository, and turn on the workflows in the tab **Actions** of the fork.
2. Push your change to `main` of the fork. The workflow **Image** builds `ghcr.io/<your name>/nami:edge`.
3. Open the settings of the new package, and change its visibility to public.
4. Set `NAMI_IMAGE=ghcr.io/<your name>/nami:edge` in `.env`, with your name in lower case.
5. Run `docker compose pull; docker compose up -d`, or `bash deploy.sh`.

**On your computer.** In a clone, run `bash deploy.sh --build` (Windows: `docker compose up -d --build`), also for each later update. The first build takes about 13 minutes with 4 CPU cores and needs about 3 GB of free memory.

The build downloads from these servers:

- Docker Hub, PyPI and GitHub;
- the package servers of Debian and Ubuntu;
- `services.gradle.org`, the Gradle plugin portal, Maven Central and the Maven repository of Google;
- the servers of Node.js and of npm packages;
- `hyperos.mi.com` (a font).

Behind a proxy, give the proxy to Docker and also to the shell: `sudo HTTPS_PROXY=http://<host>:<port> bash deploy.sh --build`. If only Docker has the proxy, each lookup of a base image waits about 125 seconds.

An image without ffmpeg is about 200 MB smaller: `docker compose build --build-arg WITH_FFMPEG=0`. Then run `docker compose up -d`. She sees only the thumbnail of an animated sticker, cannot watch videos, and does not understand voice messages. `deploy.sh` does not use this option.

## Run without Docker

You need Python 3.15 and a clone of the repository.

1. Copy `.env.example` to `.env`. Set `TG_BOT_TOKEN`, `LLM_API_KEY`, `ALLOWED_CHAT_IDS=*`, `DATA_DIR=./data` and `LOG_DIR=./data/logs`.
2. Run the commands for your system.

   Linux and Mac:

   ```bash
   python3 -m venv .venv
   . .venv/bin/activate
   pip install -r requirements/requirements.txt -c requirements/requirements-lock.txt
   python -m app.main
   ```

   Windows (PowerShell):

   ```powershell
   py -3.15 -m venv .venv
   .venv\Scripts\Activate.ps1
   pip install -r requirements/requirements.txt -c requirements/requirements-lock.txt
   python -m app.main
   ```

   If PowerShell does not run `Activate.ps1`, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` one time.
3. In your group, send `/id`. Put the `chat_id` into `ALLOWED_CHAT_IDS` and your `user_id` into `OWNER_IDS`. Until then, each group that adds the bot can use it.
4. Stop the program with Ctrl+C, and start it again.

A variable of the environment wins over the same setting in `.env`. Without ffmpeg on the computer, she sees only the thumbnail of an animated sticker, and does not understand voice messages.

## Read the start log

| Line | What it tells |
|---|---|
| `Features on=... off=...` | which optional features run |
| `Setting ignored name=<NAME>` | a value is not valid, and she uses the default |
| `Privacy mode: still enabled` | she sees only the messages that call her |
| `Configuration error: ...` | she does not start until you correct this setting |
| `TG_BOT_TOKEN was refused by Telegram` | the code of the bot is wrong |
| `Ignoring group <id>`, `Ignoring private chat <id>` | The group has no owner grant or `ALLOWED_CHAT_IDS` entry. A private chat needs an ID in `OWNER_IDS`. |
| `Batch taken chat=<id> ... direct=True` | she read messages, and one of them called her |
