# Nami

Nami is an AI that lives in your Telegram group as a member. She reads the talk, joins it when she has something to say, and remembers people. She has her own day, with plans, moods and sleep.

[中文说明](docs/README_CN.md)

## Set her up

You need:

- a computer that stays on. She lives there: while it sleeps or is off, she does not answer. On Windows, open **Settings**, **System**, **Power**, and set the sleep time to **Never**. A small rented Linux server is also good, for example with Ubuntu 24.04 and 2 GB of memory;
- Telegram. It helps to have it on the same computer: [web.telegram.org](https://web.telegram.org) works in the browser;
- a little money for the AI model that she thinks with.

### 1. Install Docker

Docker is the box that she runs in. This is the longest step.

**Windows**

1. Download [Docker Desktop for Windows](https://desktop.docker.com/win/main/amd64/Docker%20Desktop%20Installer.exe), and open the file from your downloads. (Only for a computer with an Arm processor, take the Arm version from [this page](https://docs.docker.com/desktop/setup/install/windows-install/).)
2. Press **Yes** when Windows asks, and keep the choices of the installer. If it asks for a restart, restart the computer, open this page again, and continue here.
3. Press the Windows key, type `docker`, and open **Docker Desktop**. Press **Accept**. You can skip the sign-in.
4. Wait until its window says that the engine runs. If it tells you that WSL is missing or old, do what it says, or see [the page of Microsoft](https://learn.microsoft.com/windows/wsl/install).

**Mac**

Download Docker Desktop for a Mac with an [Apple chip](https://desktop.docker.com/mac/main/arm64/Docker.dmg) or an [Intel chip](https://desktop.docker.com/mac/main/amd64/Docker.dmg). Install it, open it, and press **Accept**.

**Linux, or a rented server**

Open the console of the server (the web page of your provider has one). Paste one line at a time (right-click, or Ctrl+Shift+V), and press Enter after each. If it asks for a password, type it: the screen shows nothing while you type.

If the web page cannot paste, open a terminal on your own computer (step 2 tells how). Type `ssh root@` and the address of the server (your provider shows it), press Enter, and use that window for each step.

```bash
sudo -i
```

```bash
curl -fsSL https://get.docker.com | sh
```

Much text runs over the screen for a minute or two. When it stops and you can type again, Docker is installed.

### 2. Open a terminal

A terminal is a window where you type a line and press Enter.

- **Windows:** press the Windows key (the key with the four squares), type `powershell`, press Enter.
- **Mac:** press Command and Space, type `terminal`, press Enter.
- **Linux, or a rented server:** stay in the window of step 1.

To copy a line of this page, press the button at the right end of its box. To paste in a terminal, right-click. In some windows it is Ctrl+Shift+V.

### 3. Paste this line and press Enter

```
cd ~; mkdir nami; cd nami; docker run -it --rm -u 0 -v "${PWD}:/setup" ghcr.io/yukiemiona/nami python -m app.setup; docker compose up -d
```

Docker first downloads about 180 MB. You see lines in English for some minutes: wait until it asks for a language. Then the setup asks you for one thing at a time, in your language:

| It asks for | What you do |
|---|---|
| 1. A language | Type its number. |
| 2. A bot | Send `/newbot` to [@BotFather](https://t.me/BotFather) in Telegram, and paste the code that you get. |
| 3. Permission to read the group | Send `/setprivacy` to @BotFather, choose your bot, choose **Disable**. |
| 4. Your group | Open the link that it shows, and choose the group. |
| 5. A model | Make a key at [DeepSeek](https://platform.deepseek.com/api_keys), and paste it. DeepSeek is prepaid: when the money is used up, she stops. |
| 6. The time | Type what your clock shows. |

It tests each answer at once and tells you what to correct. You can stop and paste the same line later: it keeps your answers. The second time, a line tells that the folder `nami` exists (`File exists`; on Windows, red lines with `already exists`). That is correct.

At the end, Docker starts her. When you see `Container nami  Started`, she is on her way.

### 4. Say hello

Wait one minute. Then write in your group. The first word is the `@` and the username of your bot, the one that ends in `bot`:

```
@your_nami_bot hello
```

She answers. You did it!

After a restart of the computer, open Docker Desktop (Windows and Mac). Then she comes back.

## If something goes wrong

After you correct a thing, paste the line of step 3 again.

| You see | What to do |
|---|---|
| `docker` is not recognized, or command not found | Docker is not installed yet. Do step 1, then open a new terminal. |
| Cannot connect to the Docker daemon, or error during connect | Docker does not run. Windows and Mac: start Docker Desktop, and wait until it says that the engine runs. Linux: type `systemctl start docker`. |
| permission denied (Linux) | Type `sudo -i`, and press Enter. |
| The download stops, or the setup cannot reach Telegram | Your internet connection blocks it. See [Behind a proxy](docs/HOWTO.md#behind-a-proxy). |
| She answered before, and now she does not | The computer sleeps, or it was off. Windows and Mac: start Docker Desktop. |
| The setup ended with ✓, but she does not answer | Look at her log, as the next lines tell you. |

Her log tells what she does. Open a terminal (on Linux, type `sudo -i` first), and type:

```
cd ~/nami
docker compose logs --tail 40 nami
```

| The log has | What to do |
|---|---|
| `Batch taken`, and no error after it | She read your message. Call her by the name of her bot, with the `@`. If she is silent again, open an [issue](https://github.com/YukieMiona/nami/issues). |
| `Privacy mode: still enabled` | Do question 3 again. Then remove her from the group and add her again. |
| `Ignoring group` | Remove her from the group. Turn off “Remain Anonymous” for your admin account. Add her again with your Telegram account from question 4. |
| `Primary model refused`, or `HTTP 401` | The model key or the model name is wrong. [Change your answers](#every-day), and type `n` at question 5. |
| `has no money`, or `HTTP 402` | The account of the model has no money. Top it up. |
| `Configuration error`, or `TG_BOT_TOKEN was refused` | The line names a setting. [Change your answers](#every-day), and type `n` at its question: `TG_BOT_TOKEN` is 2, `ALLOWED_CHAT_IDS` and `OWNER_IDS` are 4, `LLM_API_KEY` is 5. |
| something else | Search the [issues](https://github.com/YukieMiona/nami/issues), or open a new one. Do not paste a key or a token. |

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

To add another group, turn off “Remain Anonymous” and add her with your own Telegram account. A new supergroup waits 2 seconds for a possible upgrade notice. To end this permission, remove her from the group.

In the group, you can send `/panel`. It changes her tone, how much she talks, and when she writes first.

Open the private chat with your bot and press **START** one time. Then she can tell you when the model fails, and you can talk with her there.

## What she does

- She answers when a member speaks to her. She also joins the talk with no invitation, and then she waits before she does it again.
- She remembers what members tell her, and she has an impression of each member.
- She has a plan and a mood for each day, and she sleeps at night. Kind and rude words change how she feels.
- She sees photos and stickers, and she collects the stickers of the group.
- She speaks English, Simplified Chinese, Traditional Chinese and Japanese.
- She can search the web, answer with voice messages, keep a diary and build in a small world of blocks. These are off until you [turn them on](docs/HOWTO.md#turn-on-more-features).
- If a member sincerely wants to know, she says that she is an AI.

| Command | Who | What it does |
|---|---|---|
| `/panel` | Owner | Her settings |
| `/help` | All members | What she can do, with buttons for games and stats |
| `/whoami` | All members | What she thinks of you |
| `/new` | All members | Start a new topic. She keeps her memories. |
| `/forgetme` | All members | She stops her notes about you and hides what she remembers from you. You can cancel this for 10 minutes. |
| `/rememberme` | All members | Turn the notes on again |

## What leaves your computer

The messages that she reads go to the AI model that you choose, because the model writes her answers. The database with her memories stays on your computer. [Privacy](docs/PRIVACY.md) gives the full list. Tell the members of your group that she reads the chat.

## More

| Page | For |
|---|---|
| [How-to](docs/HOWTO.md) | A server, a proxy, more features, a different character, backups, your own image |
| [Privacy](docs/PRIVACY.md) | Which data goes where |
| [`.env.example`](.env.example) | Each setting, with its default |
| [Changelog](docs/CHANGELOG.md) | What changed in each version |
| [AGENTS.md](AGENTS.md) and the [feature map](docs/FEATURES.md) | Change the code: the rules, and where each feature starts |

## License

[MIT](LICENSE)
