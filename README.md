<p><picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/hero-en-night.webp">
  <img src="docs/images/hero-en-day.webp" alt="Nami. By day she swims at the surface; at night she sleeps under the moon" width="100%">
</picture></p>

[中文](docs/README_CN.md)

Nami is an AI, and a member of your Telegram group. She has a mood, a plan for the day and a time to sleep. She reads the talk, and sometimes she decides to say nothing.

She runs on your computer. Her memories stay there.

> **Rin** &nbsp; you did fine at the rehearsal though<br>
> **Mio** &nbsp; i have to give a talk tomorrow and my hands are shaking<br>
> **Nami** &nbsp; Your hands shaking now just means you care about it. Deep breath, you already got through the rehearsal in one piece.

<sub>A real answer of hers. Mio and Rin are invented.</sub>

## Who she is

**She remembers people.** She keeps what you tell her, and who told her. In time she has an opinion of each of you. `/whoami` tells you hers.

**She has days.** The water line in the picture above is a mood across one day. Kind words lift it, and rude words pull it down. At night she sleeps.

**She can stay silent.** You set how often she joins on her own. When she decides not to speak, [the control app](docs/HOWTO.md#open-the-control-app) shows you why.

<p><picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/app-en-dark.webp">
  <img src="docs/images/app-en-light.webp" alt="Two pages of the control app with sample data: how the members of a group made her feel, and the times she spoke or chose not to" width="100%">
</picture></p>

**You can ask her to forget.** Any member can send `/forgetme`. She deletes her notes about that person and writes no new ones.

She writes English, Chinese and Japanese. She sees photos and stickers. [With more setup](docs/HOWTO.md#turn-on-more-features) she can search the web, send voice messages, keep a diary, and build in a small world of blocks. If you sincerely ask, she tells you that she is an AI.

## Set up

No knowledge of servers is necessary. You need three things:

- **A computer that stays on.** Windows, Mac or Linux. She cannot answer while it sleeps. On Windows, set the sleep time to **Never** in **Settings**, **System**, **Power**. Keep a laptop open and connected to power. A rented Linux server with 2 GB of memory is also sufficient.
- **Telegram, and a group** where you can add members. On the computer where you do the setup, [web.telegram.org](https://web.telegram.org) works in the browser.
- **An account at a model service,** with a small amount of money in it. The setup shows you where to make it.

### 1. Install Docker

Docker is the program that runs her. Open the part for your computer.

<details>
<summary><b>Windows</b></summary>

1. Download [Docker Desktop for Windows](https://desktop.docker.com/win/main/amd64/Docker%20Desktop%20Installer.exe), and open the file. Most computers need this one. If **Settings**, **System**, **About** says `ARM-based processor`, use [this page](https://docs.docker.com/desktop/setup/install/windows-install/).
2. Press **Yes** when Windows asks, and keep the choices of the installer. If it asks for a restart, restart the computer and come back to this page.
3. Press the Windows key, type `docker`, and open **Docker Desktop**. Press **Accept**. You can skip the sign-in.
4. Wait until the window says that the engine runs. If it tells you that WSL is missing or old, do what it says, or see [the page of Microsoft](https://learn.microsoft.com/windows/wsl/install).

</details>

<details>
<summary><b>Mac</b></summary>

Download Docker Desktop for an [Apple chip](https://desktop.docker.com/mac/main/arm64/Docker.dmg) or an [Intel chip](https://desktop.docker.com/mac/main/amd64/Docker.dmg). Install it, open it, and press **Accept**.

</details>

<details>
<summary><b>Linux, or a rented server</b></summary>

Open the console of the server. The web page of your provider has one. Sign in as `root`, with the password from your provider. If you cannot paste there, open a terminal on your own computer (step 2), type `ssh root@` and the address of the server, and press Enter. If it asks to continue, type `yes`.

Paste these lines one at a time, and press Enter after each. If it asks for a password, type it: the screen shows nothing while you type.

```bash
sudo -i
```

```bash
curl -fsSL https://get.docker.com | sh
```

The second line writes text for a minute or two. Docker is installed when you can type again.

</details>

### 2. Open a terminal

| System | How |
|---|---|
| Windows | Press the Windows key, type `powershell`, press Enter. |
| Mac | Press Command and Space, type `terminal`, press Enter. |
| Linux, or a rented server | Stay in the window of step 1. |

To paste in a terminal, right-click. In some windows it is Ctrl+Shift+V.

### 3. Paste this line

```
cd ~; mkdir nami; cd nami; docker run -it --rm -u 0 -v "${PWD}:/setup" ghcr.io/yukiemiona/nami python -m app.setup; docker compose up -d
```

Press Enter. Docker downloads about 180 MB and writes lines in English for some minutes. Then the setup asks six questions, in your language:

| Question | Your answer |
|---|---|
| 1. Language | Type its number. |
| 2. Bot | Send `/newbot` to [@BotFather](https://t.me/BotFather) in Telegram, and paste the code that you get. |
| 3. Permission to read the group | Send `/setprivacy` to @BotFather, choose your bot, choose **Disable**. |
| 4. Group | Open the link that it shows, on your phone or your computer, and choose the group. |
| 5. Model | Make a key at [DeepSeek](https://platform.deepseek.com/api_keys), and paste it. DeepSeek is prepaid: when the money is used up, she stops. |
| 6. Time | Type what your clock shows. |

The setup tests each answer and tells you what to correct. You can stop and paste the same line later: it keeps your answers. The second time, a message says that the folder `nami` exists. That is correct.

Docker starts her at the end. The last line has `Container nami  Started`.

### 4. Say hello

Wait one minute. Then write in the group, with the username of your bot:

```
@your_nami_bot hello
```

On Windows and Mac, open Docker Desktop after each restart of the computer. She then comes back.

## Talk to her

| Command | Who | What it does |
|---|---|---|
| `/panel` | Owner | Her settings |
| `/help` | All members | What she can do, with buttons for games and stats |
| `/whoami` | All members | What she thinks of you |
| `/new` | All members | Start a new topic. She keeps her memories. |
| `/forgetme` | All members | She deletes her notes about you, hides the memories from your messages, and writes no new ones. `/rememberme` brings them back within 10 minutes. |
| `/rememberme` | All members | Turn the notes on again |

`/panel` sets her tone, how often she joins, and when she writes first. Open the private chat with your bot and press **START** one time. Then she can tell you when the model fails, and you can talk with her there.

## If something goes wrong

After you correct a thing, paste the line of step 3 again.

<details>
<summary><b>The setup stops, or she does not answer</b></summary>

| You see | What to do |
|---|---|
| `docker` is not recognized, or command not found | Docker is not installed yet. Do step 1, then open a new terminal. |
| Cannot connect to the Docker daemon, or error during connect | Docker does not run. Windows and Mac: start Docker Desktop, and wait until it says that the engine runs. Linux: type `systemctl start docker`. |
| permission denied (Linux) | Type `sudo -i`, and press Enter. |
| The download stops, or the setup cannot reach Telegram | Your internet connection blocks it. See [Behind a proxy](docs/HOWTO.md#behind-a-proxy). |
| She answered before, and now she does not | The computer sleeps, or it was off. Windows and Mac: start Docker Desktop. |
| The setup ended with ✓, but she does not answer | Look at her log, as the next lines tell you. |

</details>

<details>
<summary><b>Read her log</b></summary>

Open a terminal (on Linux, type `sudo -i` first), and type:

```
cd ~/nami
docker compose logs --tail 40 nami
```

| The log has | What to do |
|---|---|
| `Batch taken`, and no error after it | She read your message. Call her with `@` and the username of the bot. If she is silent again, open an [issue](https://github.com/YukieMiona/nami/issues). |
| `Privacy mode: still enabled` | Do question 3 again. Then remove her from the group and add her again. |
| `Ignoring group` | Remove her from the group. Turn off “Remain Anonymous” for your admin account. Add her again with your Telegram account from question 4. |
| `Primary model refused`, or `HTTP 401` | The model key or the model name is wrong. [Change your answers](#every-day), and type `n` at question 5. |
| `has no money`, or `HTTP 402` | The account of the model has no money. Top it up. |
| `Configuration error`, or `TG_BOT_TOKEN was refused` | The line names a setting. [Change your answers](#every-day), and type `n` at its question: `TG_BOT_TOKEN` is 2, `ALLOWED_CHAT_IDS` and `OWNER_IDS` are 4, `LLM_API_KEY` is 5. |
| something else | Search the [issues](https://github.com/YukieMiona/nami/issues), or open a new one. Do not paste a key or a token. |

</details>

## Every day

Open a terminal. On Linux, type `sudo -i` first. Then type `cd ~/nami`.

| You want to | Type |
|---|---|
| stop her | `docker compose down` |
| start her | `docker compose up -d` |
| get the newest version | `docker compose pull; docker compose up -d` |
| change your answers | `docker compose down`, then the line of step 3 again. At each question, Enter keeps your answer, and `n` asks again. |
| have her back after a restart of the computer | Windows and Mac: start Docker Desktop. Linux: nothing. She comes back without a command. |
| keep a copy of her memories | `docker compose down`, copy the folder `nami` to a safe place, then `docker compose up -d` |

Her memories are in the folder `nami/data` on your computer, and your answers are in the file `nami/.env`. That file has your secret keys: do not send it to a person.

To add another group, turn off “Remain Anonymous” and add her with your own Telegram account. To end this permission, remove her from the group.

## Privacy

The messages that she reads go to the model service that you choose, because the model writes her answers. The database with her memories stays on your computer. Tell the members of your group that she reads the chat. The [privacy page](docs/PRIVACY.md) has the full list of what goes where.

## Documentation

| Page | For |
|---|---|
| [How-to](docs/HOWTO.md) | A server, a proxy, more features, a different character, backups, your own image |
| [Privacy](docs/PRIVACY.md) | Which data goes where |
| [`.env.example`](.env.example) | Each setting, with its default |
| [Changelog](docs/CHANGELOG.md) | What changed in each version |
| [AGENTS.md](AGENTS.md) and the [feature map](docs/FEATURES.md) | Change the code: the rules, and where each feature starts |

## License

[MIT](LICENSE)
