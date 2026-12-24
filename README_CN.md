# Nami（小鲸）

小鲸是一个 Telegram 机器人，她像群成员一样参与群聊。她会看群里的消息，有话想说时才回复。她记得群里的人，也有自己每天的作息和心情。

她用 Python、[aiogram](https://docs.aiogram.dev/) 和 SQLite 写成，支持任何兼容 OpenAI 的模型接口（默认 DeepSeek）。她运行在一个小容器里。

[English](README.md)

## 她会做什么

- 有人跟她说话时，她会回答。有时没人提到她，她也会加入聊天。
- 她会控制节奏。一串消息停下来后，她才回复。她主动插话后，要等一段时间才会再插话。等待时间是 `INTERJECT_COOLDOWN` 除以 `INTERJECT_PACE`（默认值下为 27 秒），每插话一次都会增加。
- 如果 60 秒内群成员发了不少于 `CHAT_VELOCITY_BURST` 条消息（默认 6 条），她不会主动插话。有人跟她说话时，她仍然会回答。
- 她会保存长期记忆和对每个成员的简短印象。聊天内容和某条记忆有关时，她会在回复里用上这条记忆。检索会用关键词、全文和可选的向量检索搜索全部历史。
- 她每天会做一个大致的计划和一条心情曲线，两者都会影响她说话的方式。晚上她会睡觉。
- 别人怎么对她，会改变她的心情和她对这个人的亲近程度。她会开心、会调侃、也会受伤，这种感觉会在她的回复里持续 30 分钟。
- 如果有人真诚地问，她会说自己是 AI。
- 群里安静时，她能先发起一个话题。每个群都可以在 `/panel` 里暂停这个功能。
- `/forgetme` 会停止她对你的个人记录，并隐藏来自你消息的记忆和你告诉她的贴纸内容。`/rank` 和周报也不列出你。10 分钟内可以撤销。`/rememberme` 会重新开始记录。
- 她能看照片和静态贴纸。你告诉她贴纸画的是什么，她会记住。她能学会群里的贴纸并拿来用，还能概括链接内容。
- 她会说英文、简体中文、繁体中文和日文。`BOT_LOCALE` 设置默认语言。每个聊天可以用 `/lang` 改成自己的语言。

## 命令

主人是 `OWNER_IDS` 里的 Telegram 用户，即运行这个机器人的人。

| 命令 | 谁能用 | 作用 |
|---|---|---|
| `/panel` | 主人 | 设置：性格、节奏、主动消息、感受、维护 |
| `/whoami` | 所有人 | 你的资料和小鲸对你的印象 |
| `/help` | 所有人 | 她能做什么 |
| `/forgetme` | 所有人 | 停止个人记录，并隐藏来自你的记忆（10 分钟内可撤销） |
| `/rememberme` | 所有人 | 重新启用个人记录 |
| `/world` | 主人，在私聊中 | 设置 `WORLD_ENABLED=true` 后，发送她的方块世界的地图和她周围的景象，并显示天数、时间、天气、她所在的地点、她的目标、她想做的事、她最后一条笔记和今天去过的次数 |

`/help` 和 `/panel` 里列有其他命令，例如游戏、统计和 `/status`。

## 快速开始

你需要 3 样东西：Docker（能运行 `docker compose` 命令）、机器人 token 和模型 API key。token 从 [@BotFather](https://t.me/BotFather) 获取。模型必须兼容 OpenAI。以 root 身份或用 `sudo` 运行这些命令：普通用户不能写入 `/opt`，`deploy.sh` 还要用 `chown` 修改 `./data` 的所有者。从第二次运行开始，`deploy.sh` 用 `ops/backup_db.py` 备份 `data/bot.db`，所以主机还需要 `python3`。

`deploy.sh` 从 `ghcr.io` 下载发布的镜像（支持 amd64 和 arm64）。机器人需要访问 `api.telegram.org` 和你的模型的地址。不用 Docker 启动时需要访问 PyPI。

如果主机只能通过 HTTP 代理访问互联网，在 `.env` 里设置 `HTTPS_PROXY=http://<主机>:<端口>`。机器人随后通过这个代理发送 Telegram 请求和模型请求。把本地服务的名称（例如 `searxng`）写进 `NO_PROXY`。

下载镜像时不使用 `.env` 里的代理。下载使用 Docker 守护进程的代理。在 Linux 上，参阅 Docker 文档的“Configure the daemon to use a proxy”。

- 机器人使用容器里的每个代理变量。Docker 也把 Docker 客户端配置（`~/.docker/config.json`）里的代理传给容器。
- 发送 Telegram 请求时，机器人只读取地址以 `http://` 开头的 `HTTPS_PROXY` 和 `HTTP_PROXY`。它不使用 `ALL_PROXY`、以 `https://` 开头的代理地址和 SOCKS 代理。
- 这些请求不使用代理：嵌入服务（`EMBEDDING_BASE_URL`）、语音服务（`STT_BASE_URL`、`TTS_BASE_URL`）、网页搜索（`SEARXNG_BASE_URL`）和链接预览。

```bash
git clone https://github.com/YukieMiona/nami.git /opt/nami
cd /opt/nami
cp .env.example .env && chmod 600 .env
# 编辑 .env：填写“必填”块里的 3 项（TG_BOT_TOKEN、LLM_API_KEY、ALLOWED_CHAT_IDS=*），再设置 BOT_LOCALE。
# 3 项中有一项为空，或者还是示例值时，机器人不会启动。
bash deploy.sh
```

`ops/` 里的备份和看门狗脚本默认代码在 `/opt/nami`。克隆到这个路径，它们就能直接使用。`deploy.sh` 会下载镜像、修正 `./data` 的所有者（容器以 uid 10001 运行）并启动服务。更新时先运行 `git pull`，再运行一次 `bash deploy.sh`。数据保存在 `./data` 里。

`.env` 里的 `NAMI_IMAGE` 用来选择其他镜像：`ghcr.io/yukiemiona/nami:edge` 跟随 `main`，写版本号（例如 `:0.1.0`）时镜像保持不变。默认是 `:latest`，即最新的正式版本。

### Windows 上使用 Docker Desktop

这个方法用 Docker Desktop 4.101.0 测试过一次。`deploy.sh` 需要 bash，所以在 PowerShell 里使用 `docker compose`：

```powershell
git clone https://github.com/YukieMiona/nami.git
cd nami
Copy-Item .env.example .env
# 编辑 .env：填写“必填”块里的 3 项，再设置 BOT_LOCALE。用 UTF-8 编码保存文件。
docker compose up -d
docker compose ps
```

再运行 `docker compose ps`，直到 `nami` 的状态显示 `(healthy)`。更新时先运行 `docker compose pull`，再运行 `docker compose up -d`。

`docker compose` 和 `deploy.sh` 有以下区别：

- 它不等待健康检查。
- 新镜像失败时，它不重新启动上一个镜像。
- 它不备份 `data/bot.db`。

状态显示 `Restarting` 或 `Exited` 时，用 `docker compose logs --tail 50 nami` 查看日志。修改 `.env`，再运行 `docker compose up -d`。

使用代理时，在 Docker Desktop 里设置它。位置是 Settings > Resources > Proxies。自己构建镜像时，在 PowerShell 里也要设置：`$env:HTTPS_PROXY = "http://127.0.0.1:<端口>"`。容器访问不到 Windows 主机的 127.0.0.1。代理在 Windows 主机的 127.0.0.1 上时，在 `.env` 里设置 `HTTPS_PROXY=http://host.docker.internal:<端口>`。

### 自己构建镜像

发布的镜像包含这个仓库的代码、提示词和文字。如果你修改了其中一项，用下面两种方式之一构建自己的镜像。

用 GitHub Actions 构建，你的主机不参与构建：

1. Fork 这个仓库，在 fork 的 **Actions** 标签页里启用工作流。
2. 把修改推送到 fork 的 `main`。工作流 **Image** 构建 `ghcr.io/<你的用户名>/nami:edge`。
3. 新的镜像包是私有的。在它的设置里把可见性改为公开，或者在主机上用运行 `deploy.sh` 的用户运行 `docker login ghcr.io`。密码是有 `read:packages` 权限的个人访问令牌（classic）。
4. 在 `.env` 里设置 `NAMI_IMAGE=ghcr.io/<你的用户名>/nami:edge`。用户名用小写。
5. 运行 `bash deploy.sh`（Windows：先运行 `docker compose pull`，再运行 `docker compose up -d`）。

在自己的主机上构建时，运行 `bash deploy.sh --build`（Windows：`docker compose up -d --build`）。以后每次更新也要加 `--build`。只运行 `bash deploy.sh` 会下载发布的镜像，它不包含你的修改。第一次构建还会构建控制应用。在 4 个 CPU 核心的主机上，这一步约需 13 分钟和约 3 GB 可用内存。之后如果 `web-miuix/` 没有改动，构建会使用 Docker 的缓存。构建时从这些服务器下载：

- Docker Hub、PyPI 和 GitHub；
- Debian 和 Ubuntu 的软件源；
- `services.gradle.org`、Gradle 插件门户、Maven Central 和 Google 的 Maven 仓库；
- `hyperos.mi.com`（字体）。

使用代理时，构建需要在两个位置设置代理：

1. Docker 守护进程，和下载时相同。
2. 运行 `deploy.sh` 或 `docker compose` 的 shell。构建客户端自己获取 Docker Hub 的 token。例如：`sudo HTTPS_PROXY=http://<主机>:<端口> bash deploy.sh --build`。

只有守护进程设置了代理时，每次查找基础镜像都要等约 125 秒。之后查找失败，或者构建使用本地的镜像副本。

### 关闭隐私模式

隐私模式开着时，她只能看到提到她的消息。

1. 在 @BotFather 里发送 `/setprivacy`。
2. 选择你的机器人。
3. 选择 **Disable**。

如果隐私模式还开着，启动日志会提示你。Telegram 只对修改之后才加入的群应用这项设置。如果机器人已经在群里，先把它移出群，再重新加入。

### 把机器人加入群并取得 ID

第一次启动前，你不知道群 ID 和你自己的用户 ID。按以下顺序取得。

1. 在 `.env` 里设置 `ALLOWED_CHAT_IDS=*`（任意群），启动机器人。此时私聊还没有开放。用户不在 `OWNER_IDS` 里时，她忽略这个用户的私聊。
2. 在 Telegram 里把机器人加入你的群。
3. 在群里发送 `/id`。她回复两行：`chat_id=<数字>` 和 `user_id=<数字>`。群 ID 带负号（例如 `-100123456789`）。用户 ID 是发送命令的成员的 ID，也就是你的 ID。
4. 在 `.env` 里，把 `chat_id` 填入 `ALLOWED_CHAT_IDS`（多个群用逗号分隔），把你的 `user_id` 填入 `OWNER_IDS`。
5. 再运行一次 `bash deploy.sh`，用新值重启机器人。

完成第 5 步后，只有 `ALLOWED_CHAT_IDS` 里的群会得到回复。你可以使用 `/panel`，也可以和她私聊。如果某个聊天没有得到回复，日志里有 `Ignoring group <id>` 或 `Ignoring private chat <id>` 一行，行里的 ID 就是你必须添加的 ID。

token 错误时，启动结束，日志里有 `TG_BOT_TOKEN was refused by Telegram; get a token from @BotFather` 一行，退出码为 2。设置缺失，或者设置还是示例值时，日志里有 `Configuration error` 一行，退出码也是 2。新镜像以退出码 2 退出时，`deploy.sh` 显示最后 50 行日志，并以退出码 2 退出：

- 有上一个镜像时，`deploy.sh` 重新启动上一个镜像。上一个镜像也以退出码 2 退出时，`deploy.sh` 停止容器。
- 没有上一个镜像时（首次安装），`deploy.sh` 停止容器。

修改 `.env`，再运行 `bash deploy.sh`。看门狗定时任务（`ops/install_watchdog.sh`）可以重新启动已停止的容器。它每小时的重启次数有上限。

### 检查启动结果

启动日志里有一行 `Features on=... off=...`，列出哪些可选功能在运行（例如 `web_search`、`speech_to_text`、`embeddings`、`world`）。数字设置的值错误时，她不使用这个值，日志里有 `Setting ignored name=<NAME>` 一行，行里写明她使用的默认值。

每次启动时，她把 Telegram 显示名称改为 `BOT_LOCALE` 的名称（名称相同时不改）。`en` 和 `ja` 是 `Nami`，`zh` 是 `小鲸`，`zh-tw` 是 `小鯨`（`locales/<locale>.json` 里的 `bot_name_fallback`）。她还设置简介和短简介（`app/main.py` 里的 `BOT_DESCRIPTIONS` 和 `BOT_SHORT_DESCRIPTIONS`）。所以在 @BotFather 里设置的名称或简介，下次启动时会改回去。Telegram 拒绝修改时，日志里有 `Bot name not set` 或 `Bot description not set` 一行。

消息到达她时，她每取走一批消息，日志里就有一行：`Batch taken chat=<id> turns=<数量> messages=<消息 ID> direct=<True 或 False>`。`direct=True` 表示有成员叫了她，或者回复了她。

## 不用可选服务时能做什么

不用这些服务，机器人也能运行。每个服务只增加一个功能，你设置对应的设置之前，这个功能保持关闭。每个服务在 `ops/` 里有自己的文件夹，里面有构建和运行说明。

| 功能 | 打开功能的设置 | 服务文件夹 | 服务的内存上限 |
|---|---|---|---|
| 网络搜索（`web_search` 工具）和爱好任务 | `TOOLS_ENABLED=true` 和 `SEARXNG_BASE_URL`（爱好任务：`HOBBY_ENABLED=true` 和 `SEARXNG_BASE_URL`） | `ops/searxng` | 300 MB（见它的 README 里的 `mem_limit`；测试中用了 157 MB） |
| 语音消息转文字 | `STT_BASE_URL`（和 `STT_MODEL`） | `ops/sensevoice`（CPU，小）或 `ops/faster_whisper` | `ops/sensevoice` 为 640 MB；`ops/faster_whisper`：未测量（它的 compose 文件没有上限） |
| 记忆召回里的向量检索 | `MEMORY_VECTOR_ENABLED=true` 和 `EMBEDDING_BASE_URL` | `ops/qwen-embed` | 700 MB |

没有服务时，对应功能保持关闭，机器人的其余部分不受影响。召回只用关键词和全文检索。语音消息不转文字。她不能搜索网络。`STT_*` 设置也可以指向托管的 API，不一定用 `ops/` 里的服务。

## 不用 Docker

你需要 Python 3.12（`Dockerfile` 使用的版本）和 `python3-venv`。以下命令在克隆目录里运行机器人，安装命令和 `Dockerfile` 相同。

1. 把 `.env.example` 复制为 `.env`。
2. 在 `.env` 里填写“必填”块里的 3 项。
3. 在 `.env` 里设置 `DATA_DIR=./data` 和 `LOG_DIR=./data/logs`。普通用户不能写入 `.env.example` 里的 `/data`。
4. 运行你的系统对应的命令。

Linux 和 macOS：

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt -c constraints.txt
python -m app.main
```

Windows（PowerShell）：

```powershell
py -3.12 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt -c constraints.txt
python -m app.main
```

如果 PowerShell 不运行 `Activate.ps1`，运行一次 `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`。用 UTF-8 编码保存 `.env`。`.env` 不是 UTF-8 文本时，启动结束，日志里有 `Configuration error` 一行。PowerShell 5.1 的 `Out-File` 写的文件就不是 UTF-8 文本。在 Windows 上，`data/provider_keys.json` 使用所在文件夹的访问权限。权限 600 只在 Linux 和 macOS 上有效。

机器人读取启动目录里的 `.env`。环境变量和 `.env` 里有同一个设置时，使用环境变量。在双引号里的值中，Docker Compose 还展开 `\n` 和 `${VAR}`，机器人不展开。机器人启动时会创建 `./data`。

主机只在两种情况下需要 ffmpeg。一种是她查看动画贴纸、视频贴纸、GIF 和视频片段的画面（`app/media.py`）。另一种是处理链接页面里的视频（`WATCH_LINKS_ENABLED=true`，默认关闭；`app/watch.py`）。没有 ffmpeg 时，机器人也能启动和运行。遇到动画贴纸时，她改用缩略图，并在第一次查看动画时（不是启动时）在日志里写 `ffmpeg not found; animations fall back to the thumbnail` 一行。链接里的视频会得到 `Link watch unavailable` 一行。

Docker 镜像默认安装 ffmpeg。要去掉 ffmpeg，用 `docker compose build --build-arg WITH_FFMPEG=0`（或 `docker build --build-arg WITH_FFMPEG=0 .`）构建，再用 `docker compose up -d` 启动。镜像约小 448 MB（测得 ffmpeg 层占 448 MB）。带 ffmpeg 和 adb 的镜像约 960 MB。这个值于 2026-12-06 测得。

## 更换人设

| 内容 | 位置 |
|---|---|
| 她回应的名字 | `BOT_NAMES`（用逗号分隔）。留空：只回应她的 Telegram 显示名。 |
| 她的头像外观 | `SELF_LOOK`。留空：代码里的默认文字（一个鲸鱼娘，英文）。用 `BOT_LOCALE` 的语言书写。 |
| 人设和回复的语言 | `BOT_LOCALE`：`en`、`zh`、`zh-tw` 或 `ja` |
| 基础性格 | `PERSONA_TONE`：`normal`、`mild` 或 `savage`。它选择 `traits_normal.txt`、`traits_mild.txt` 或 `traits_savage.txt`。 |
| 她的性格文字 | 每种语言（`en`、`zh`、`zh-tw`、`ja`）的 `prompts/<locale>/core_persona.txt` 和 `prompts/<locale>/traits_<tone>.txt` |
| 只有模型读取的任务（记忆、摘要、计划、图片、她的世界） | `prompts/en/*.txt`：`memory_extract`、`memory_profile`、`summaries`、`planner_day`、`planner_mood`、`planner_week`、`media_pick`、`media_tag`、`media_vision`、`world_note`、`world_visit`。某种语言没有对应文件时，使用英文文件（`app/prompt_files.py`）。 |

`Dockerfile` 把 `prompts/` 复制进镜像（`COPY prompts ./prompts`）。`app/prompt_files.py` 对每个进程读取一次代码里的 `prompts/` 文件夹（容器里是 `/app/prompts`），并且没有用于其他文件夹的设置。所以，修改提示词文件后，用下面两种方式之一让运行中的容器生效：

- 构建并重启：参阅[自己构建镜像](#自己构建镜像)。
- 挂载文件夹并重启：在 `docker-compose.yml` 里，把 `- ./prompts:/app/prompts:ro` 加到服务的 `volumes:` 下，运行 `docker compose up -d`。之后每次编辑文件，运行 `docker compose restart nami`。uid 10001 必须能读取这些文件。

修改 `BOT_NAMES`、`SELF_LOOK`、`BOT_LOCALE` 或 `PERSONA_TONE` 只需要重启。保留文件里的占位符（例如 `core_persona.txt` 里的 `{name}`）。

## 配置

所有设置都在 `.env` 里。[`.env.example`](.env.example) 列出了每一项及其默认值。下表是常改的设置：

| 设置 | 默认值 | 含义 |
|---|---|---|
| `TG_BOT_TOKEN` | 必填 | @BotFather 给的 token |
| `LLM_API_KEY` | 必填 | 模型接口的 key |
| `LLM_BASE_URL`、`LLM_MODEL` | DeepSeek | 任意兼容 OpenAI 的接口和模型 |
| `LLM_API_KEY_REPLY`、`LLM_API_KEY_VISION`、`LLM_API_KEY_BACKGROUND`、`LLM_API_KEY_WORLD` | 空 | 主模型某一类用途的 key。变量为空时，机器人使用 `LLM_API_KEY`。`REPLY`：她对人说的内容。`VISION`：图片描述。`BACKGROUND`：记忆、画像、摘要、计划、爱好和日记。`WORLD`：她的世界。如果接口以 HTTP 401 或 403 拒绝某一类用途的 key，机器人用 `LLM_API_KEY` 把这个请求再发送一次。接口地址、模型和备用模型不变。备用模型不使用这些 key。使用自己 key 的用途有自己的主模型冷却时间：这个 key 失败或被拒绝（HTTP 429）时，其他 key 的用途不转给备用模型。 |
| `LLM_FALLBACK_BASE_URL`、`LLM_FALLBACK_MODEL`、`LLM_FALLBACK_API_KEY` | 空 | 备用模型。每个请求先发给主模型。主模型没有回答或返回错误时，由备用模型回答这个请求。备用模型不描述图片。回复可以转给下一个模型（备用模型，或 `REPLY_MODEL_ORDER=second` 时的回复模型）时，发给主模型的请求带 `X-Request-Deadline-Ms: 16000` 和 `X-Priority: interactive` 两个请求头。主模型用 HTTP 503 和代码 `deadline_unreachable` 拒绝这个请求时，回复立即转给下一个模型。 |
| `LLM_PRIMARY_WAIT` | `LLM_TIMEOUT` 的值（`60`） | 配置了备用模型时，主模型流式回复给出第一段文字前的最长等待秒数（3 到 `LLM_TIMEOUT`）。超过这个时间，请求转给备用模型。不是流式的调用有一次完整的尝试（`LLM_TIMEOUT`）。主模型超时后，请求不再发给主模型。网络错误在 1 秒内出现时，请求再发给主模型一次。主模型的调用在 300 秒内没有回答时，图片描述的总时间为这个值。 |
| `LLM_IMAGE_TIMEOUT` | `60` | 带图片的请求每次尝试的最长秒数，包括照片、贴纸、视频和颜色探测。纯文字请求仍使用 `LLM_TIMEOUT`。图片请求的总时间为 `LLM_TOTAL_TIMEOUT`；如果 `LLM_IMAGE_TIMEOUT` 更大，则为 `LLM_IMAGE_TIMEOUT`。有效范围为 5 到 300 秒。使用默认值时，图片请求最长可用 60 秒。 |
| `LLM_FALLBACK_COOLDOWN` | `0` | 备用模型回答一次后，或主模型连续失败 3 次后，请求先发给备用模型的秒数。设为 `0` 时，每个请求都先发给主模型。 |
| `REPLY_PROVIDER` | 空 | 直接回复（成员呼叫她或回复她）使用的模型。为空时，由主模型回答。设为 `anthropic` 时，每条直接回复先由 Anthropic Messages API 回答：每条直接回复的聊天文本（提示词、历史记录和新消息）发送给 Anthropic。插话和其他所有用途仍使用主模型（`REPLY_MODEL_FOR` 设为 `all` 时除外）。Anthropic 返回错误、在 `LLM_TIMEOUT` 秒内没有回答或拒绝回答时，由主模型回答这条回复，然后由备用模型回答。 |
| `REPLY_MODEL_FOR` | `direct` | 回复模型写哪些消息。`direct`：只写直接回复。`all`：还写她加入聊天的回复，以及她主动发出的消息。设为 `all` 时，没有成员呼叫她，聊天的最近消息也会发送给 `REPLY_PROVIDER` 的服务商。 |
| `REPLY_MODEL_ORDER` | `first` | 回复模型和主模型的顺序，适用于 `REPLY_MODEL_FOR` 范围内的消息。`first`：回复模型先写，回复模型失败时由主模型回答。`second`：主模型先写，只有主模型失败或处于拒绝后的冷却时间内时，才由回复模型回答；备用模型排在回复模型之后。设为 `second` 时，只有这些请求的聊天文本会发送给回复模型的服务商。没有设置 `REPLY_PROVIDER` 时，`second` 不起作用。 |
| `WORLD_MODEL_PROVIDER` | 空 | 她的世界探访使用的模型。为空时，由主模型回答。设为 `anthropic` 时，探访的每次调用先由回复模型（`REPLY_MODEL`）回答，包括工具调用：探访的世界文本（她的房间、她的笔记）发送给 Anthropic。Anthropic 返回错误时，由主模型回答这次调用，然后由备用模型回答。出错或没有剩余时间后的 60 秒内，后续调用跳过 Anthropic。直接回复不使用它：直接回复由 `REPLY_PROVIDER` 决定。必须设置 `ANTHROPIC_API_KEY`。 |
| `MODEL_PROVIDERS` | 空 | 更多模型端点，格式为 JSON 列表。每一项有 `name`、`format`（`openai-chat`、`openai-responses`、`anthropic-messages` 或 `gemini-generate`）、`base_url` 和 `key_env`。`key_env` 是保存密钥的环境变量的名称，名称必须以 `_API_KEY` 结尾。`gemini-generate` 是 Gemini 的原生 API（基础地址 `https://generativelanguage.googleapis.com/v1beta`）：使用这个格式时，`llm_calls` 记录 Gemini 的缓存 token 和思考 token。顺序项的 effort 是 Gemini 的思考级别（`xhigh` 和 `max` 对应 `high`；`none` 不发送级别）。设置、日志和控制应用的回答都不包含密钥。`primary`（`LLM_*`）、`fallback`（`LLM_FALLBACK_*`）和 `anthropic`（`ANTHROPIC_API_KEY`、`REPLY_MODEL`）是上面各项设置对应的服务商。没有 `MODEL_USE_*` 设置引用的服务商不会收到请求。机器人只从环境变量读取这项设置：`env_override.json` 和控制应用不能修改它，所以修改基础地址或密钥变量必须能访问主机。使用 `http://` 的基础地址必须是 `localhost`、回环地址或私有 IP 地址（`10.x`、`172.16-31.x`、`192.168.x`）。其他主机必须使用 `https://`：本地网络中的主机名（例如 compose 服务名 `http://ollama:11434/v1`）和 `100.64.0.0/10` 的地址也是这样。顺序引用的服务商没有设置密钥变量时，这个顺序会被拒绝。主人可以通过控制 API 设置服务商的密钥（`POST /api/models/key/<name>`）。密钥保存在 `data/provider_keys.json`（权限 600），立即生效，并优先于环境变量中的密钥。`DELETE /api/models/key/<name>` 删除这个密钥，之后机器人重新使用环境变量中的密钥。回答最多显示密钥的最后 4 个字符。每一项可以有 `headers`：最多 8 个额外请求头的 JSON 对象。值有 1 到 200 个可见 ASCII 字符。名称 `authorization`、`proxy-authorization`、`x-api-key`、`x-goog-api-key`、`host`、`content-type`、`content-length`、`cookie` 和 `transfer-encoding` 被拒绝。值中的 `{session}` 是每个进程的一个随机 ID。`headers` 没有设置 `x-opencode-session` 时，`opencode.ai` 上的主机收到带这个 ID 的 `x-opencode-session`。主人可以通过控制 API 添加、修改和删除更多服务商 ：`GET /api/models/presets`、`POST /api/models/provider/<name>`（`preset`、`format`、`base_url`、`headers`、`key`，每个字段都可省略）和 `DELETE /api/models/provider/<name>`。机器人把这些服务商保存在 `env_override.json` 的 `MODEL_PROVIDERS_APP` 中，没有 `key_env`；密钥保存在 `data/provider_keys.json`。修改立即生效。机器人不从环境变量读取 `MODEL_PROVIDERS_APP`。`MODEL_PROVIDERS` 中的服务商优先于控制应用中同名的服务商，控制应用不能修改或删除它。`MODEL_USE_*` 顺序引用服务商时，删除被拒绝；删除服务商时也删除它保存的密钥。保存密钥时，密钥绑定到服务商基础地址的主机。服务商的主机不变时，机器人才使用这个密钥。服务商的基础地址换到另一个主机后，服务商没有密钥，直到主人提供新的密钥。旧版本保存的密钥没有主机：机器人下次启动时把它绑定到当前的主机。`GET /api/models/presets` 还给出每个预设的 `keys_url`（创建密钥的页面）和 `docs_url`。 |
| `MODEL_USE_REPLY`、`MODEL_USE_BACKGROUND`、`MODEL_USE_WORLD`、`MODEL_USE_VISION` | 空 | 一种用途的模型及其顺序，格式为 JSON 列表：`[{"provider":"openai","model":"gpt-5"},{"provider":"primary"},{"provider":"fallback"}]`。用途有四种：她的回复、没有人等待的后台工作、她的世界探访、图片描述。设置为空时，用途使用上面各项设置的顺序（`REPLY_PROVIDER`、`REPLY_MODEL_ORDER`、`WORLD_MODEL_PROVIDER`、`WORLD_MODEL_ORDER`）。排在 `primary` 之前的模型先回答一次。排在 `primary` 之后的模型在主模型失败或处于冷却时间内时回答。只有列表把备用模型写在最后一项时，备用模型才回答。`primary` 或 `fallback` 项的模型名称为这种用途选择该端点的另一个模型。服务商的项可以有 `"effort"`（`none`、`low`、`medium`、`high`、`xhigh`、`max`）：OpenAI 格式把它作为推理强度发送；没有 `effort` 时不发送。会思考的模型把思考按输出计费，所以 `low` 的费用较低。列表没有 `primary` 时，只有列表中的模型回答；回复的列表必须包含 `primary`。设置 `MODEL_USE_REPLY` 后，`REPLY_PROVIDER` 和 `REPLY_MODEL_ORDER` 不起作用（`MODEL_USE_WORLD` 对应 `WORLD_MODEL_PROVIDER` 和 `WORLD_MODEL_ORDER`），日志中有一行 WARN 说明。一种用途的聊天文本会发送给回答它的每个服务商。在控制应用中的修改立即生效。 |
| `WORLD_MODEL_ORDER` | `first` | `WORLD_MODEL_PROVIDER=anthropic` 时，探访中每次调用的世界模型和主模型的顺序。`first`：世界模型先回答每次调用，世界模型失败时由主模型回答。`second`：主模型先回答，只有主模型失败或处于冷却时间内时，才由世界模型回答；备用模型排在世界模型之后。`REPLY_MODEL_ORDER` 不改变探访，`WORLD_MODEL_ORDER` 不改变回复。 |
| `REPLY_MODEL`、`REPLY_EFFORT`、`ANTHROPIC_API_KEY` | `claude-haiku-5-5`、`low`、空 | `REPLY_PROVIDER=anthropic` 使用的模型、思考强度（`low`、`medium`、`high`、`xhigh` 或 `max`）和密钥。`REPLY_PROVIDER=anthropic` 时必须设置密钥。 |
| `ANTHROPIC_WORKSPACE_ID` | 空 | 密钥不属于工作区时使用的工作区 ID（`wrkspc_...`）。设置后，发往 Anthropic 的每个请求都带有 `anthropic-workspace-id` 请求头。 |
| `JEV_API_KEY` | 空 | 设置后，在回复后以及带有效提示的未被呼叫回合前，把最近 8 行群聊发送到 TypeSafe（Jev）。不发送私聊，只有两个例外：下面的重复检查；开启 `PROACTIVE_DM_FOLLOW_UP` 时，主人私聊的最后几行和她的追加草稿会发送到 Jev，用于结束判断和计划检查。名字、handle、邮箱、链接和屏蔽名已替换。不发送她自己的发言、图片描述和 `/forgetme` 成员的文字。其余成员文字按原文发送。另有两项仅限群聊的检查发送她自己的文字：未被呼叫回合的回复草稿和新的私人笔记。重复检查在群聊和主人私聊中发送她自己的文字：回复中与她最近 10 分钟内某行话题相同的气泡，以及那一行。笔记检查在群聊和主人私聊中发送她关于同一成员的两条私人笔记：两条笔记有相同的话题词时，在她说出一条笔记后，或在她保存新笔记前发送。笔记中，该聊天成员的名字也已替换。她自己的文字中，handle、邮箱、链接、屏蔽名和 `/forgetme` 成员的名字已替换，其他名字按原文发送。每段文字只做上述替换，然后发送到 `JEV_BASE_URL` 的地址；设置密钥前，必须确认该服务可以读取这些聊天。设置密钥后，Jev 还会在部分未被呼叫回合前读取这些行：开放的聊天会提高她的本地概率，已结束的聊天则结束该回合。本地概率保留时段和 `/panel` 节奏。Jev 失败时使用本地概率。 |
| `OWNER_IDS` | 空 | 可以用 `/panel`、会收到告警的 Telegram 用户 ID |
| `PANEL_PORT` | `0` | 控制应用的本机端口：JSON API 及其页面（Telegram Mini App）。`0`：不启动服务。每个 API 请求必须带有 Telegram Mini App 的 `initData`：由 Telegram 为本机器人签名，签发时间不超过 1 小时，用户在 `OWNER_IDS` 中。API 修改 `/panel` 中“全部设置”的设置项，主人还可以请求重启机器人。“聊天”标签页列出允许的群和主人的私聊；主人可以修改每个聊天的语气、她加入对话的概率、主动消息的暂停状态和语言。控制应用是 `web-miuix/` 的 miuix 应用（Kotlin/Wasm），由 `Dockerfile` 构建进镜像。`/` 转到 `/m/`，即应用的文件。这些文件、提示文本（`/texts.json`）和 `/ui.json` 不含数据，不需要 `initData`。客户端的 WebView 必须支持 WebAssembly GC；不支持时，加载画面显示一条提示。页面的语言选项不修改聊天的语言。“模型”页面（“设置”标签页的第一行）用 `MODEL_PROVIDERS` 中的服务商修改每个 `MODEL_USE_*` 设置的顺序（不能修改服务商）；页面对每个服务商只显示保存密钥的变量名称和该变量是否已设置，不显示密钥。 |
| `PANEL_HOST` | `127.0.0.1` | API 监听的地址。在容器中，设置为 `0.0.0.0`，并且不要发布该端口 |
| `PANEL_URL` | 空 | 通向 `PANEL_PORT` 的公网 HTTPS 地址（Cloudflare Tunnel、反向代理或 Tailscale）。必须以 `https://` 开头，并且是主机名的根地址，不带路径。服务运行时，`/panel` 的第一页有一个打开该应用的按钮；每位主人（`OWNER_IDS`）的私聊会得到一个“面板”菜单按钮，用来打开该应用（每次启动时设置菜单按钮） |
| `ALLOWED_CHAT_IDS` | 空 | 她可以加入的群。留空表示一个都不行（默认拒绝）；`*` 表示任意群 |
| `BOT_LOCALE` | `en` | `en`、`zh`、`zh-tw` 或 `ja` |
| `BOT_NAMES` | 空 | 她会回应的名字，用逗号分隔，另外还有她的 Telegram 显示名 |
| `SELF_LOOK` | 空 | 她的头像外观，让她能谈论自己的头像。留空：代码里的默认文字（一个鲸鱼娘，英文）。 |
| `TZ_OFFSET` | `8.0` | 她的白天和夜晚相对 UTC 的小时数（默认值为 UTC+8） |
| `PERSONA_TONE` | `normal` | 基础性格 |
| `INTERJECT_PROBABILITY` | `0.25` | 没人叫她时插话的概率。大于 0 时，群里每晚第一句晚安她也会回 |
| `PROACTIVE_ENABLED` | `false` | 是否允许她主动发起话题 |
| `COST_GATE`、`COST_BUDGET_DAILY` | `shadow`、`5.0` | 每日花费上限，单位人民币元：`off`、`shadow`（记录并告警）或 `on`。设为 `on` 时，回复、付费语音转写、她主动发的消息、进入世界和手机操作在上限处停止。记忆、摘要、日程、爱好、日记和图片描述不检查预算。 |
| `COST_REPLY_RESERVE` | `0.3` | `COST_GATE=on` 时：`COST_BUDGET_DAILY` 中只给回复用的比例（0.0 到 0.9）。她主动发的消息、进入世界和手机操作用到其余部分就停止。不检查预算的任务（记忆、摘要、计划、爱好、日记、图片描述）的花费不能阻止回复，这些任务在预算用完后继续运行。所以一天的花费可以超过 `COST_BUDGET_DAILY`：超出的部分是这些任务的花费，加上一次回复的模型调用和一次在其余部分停止的任务的模型调用。 |
| `MEMORY_VECTOR_ENABLED` | `false` | 记忆检索是否加入向量检索（需要配置 `EMBEDDING_*`） |
| `WORLD_ENABLED` | `false` | 设为 `true` 时，她在醒着的时段进入自己的方块世界。默认值：每天最多 24 次（`WORLD_VISITS_PER_DAY`，1 到 48），两次之间至少 20 分钟（`WORLD_GAP_MINUTES`，10 到 720），每次最多 12 个动作（`WORLD_STEPS_PER_VISIT`，1 到 20）。文件是 `WORLD_DIR` 中的 `world.json`（留空时为 `<DATA_DIR>/world`）。进入世界时不读取聊天文字。进入世界的提示词和笔记的提示词中有她的时钟、她的心情，以及她最后 2 个不是进入世界的活动的种类和时间（来自 `activities` 表；不包括网页的文字）。在每个聊天中回复时，她可以调用工具 `world_look`：这个工具读取文件，不修改文件，提供她在世界中的位置、附近的东西、她的目标、她想做的事和她最后 3 条笔记。每次回复的提示词中还有一行文字，说明她在世界中的位置。在私聊中回复主人时，提示词中还有她的目标和她最新的 2 件想做的事。这些文字来自内存中的摘要：回复不为此读取文件。如果 `ROOM_ENABLED` 也设为 `true`，她的房间（`ROOM_DIR` 中的 `room.json`）是她在世界中的家的内部。进入世界时，她可以进入家中，在房间中放入、移动和拿出东西。她在回复中放入房间的东西，在进入世界时只显示种类。 |
| `PHONE_ENABLED` | `false` | 设为 `true` 并且设置了 `PHONE_ADB_SERIAL` 时，代码可以通过 ADB 和 Portal 应用让她在自己的 Android 手机上进行一轮操作。这个版本中没有任务启动一轮操作。默认值：每轮最多 12 个动作（`PHONE_STEPS`，1 到 30），300 秒后停止。她的工具是 `look`、`tap`（按编号点击一个元素）、`type`、`swipe`、`key`（HOME、BACK、APP_SWITCH、ENTER、DEL、WAKEUP）和 `done`。`PHONE_BLOCKED_PACKAGES` 中的包（留空时为 root 管理器、代理应用、Tailscale、Portal 应用、软件包安装程序、系统更新程序、整个设置应用，以及通知栏和快捷设置）被禁止。如果列表中没有设置应用，设置中的重置、开发者、账户和无障碍页面也被禁止。点击它们的标签被拒绝；每个动作之后，如果前台是被禁止的页面，代码发送 BACK 和 HOME。从屏幕顶部 15% 开始的向下滑动被拒绝。 |

## 工作原理

```
Telegram ──► handlers ──► decide ──► compose ──► 模型 ──► 流式发回
                │          （回不回）  （记忆、印象、
                ▼                       日程、心情）
             SQLite ◄── 后台：记忆提取、摘要、
                         日程规划、主动消息、备份
```

| 路径 | 作用 |
|---|---|
| `app/handlers/` | Telegram 路由和消息流水线（`core.py`）、提示词拼装（`compose.py`）、流式发送（`stream.py`）、`/panel` |
| `app/decide.py` | 要不要回、什么时候回 |
| `app/persona.py`、`prompts/`、`locales/` | 人设、提示词，以及四种语言的界面文字 |
| `app/memory.py`、`app/db/` | 记忆提取和检索；所有 SQLite 访问都经过 `Store` |
| `app/planner.py`、`app/feelings.py` | 每日日程、心情和感受 |
| `app/proactive.py` | 主动发起话题 |
| `app/llm.py` | 模型客户端，支持流式输出和重试 |
| `ops/` | 备份、受保护的恢复，以及主机看门狗 |

## 测试与静态检查

需要 Python 3.12。

```bash
pip install -r requirements.txt -r requirements-dev.txt
ruff check .
python tests/run_all.py -j 1          # 全部 25 个测试套件
python tests/run_all.py -k memory     # 只跑一个套件
```

测试全部离线运行：有一个守卫会阻止网络访问、真实的 `.env` 文件和生产数据库。

25 个套件中有 15 个需要 aiogram，媒体套件还会用到 ffmpeg。要运行全部套件，使用一个依赖版本与 `requirements.txt` 和 `requirements-dev.txt` 一致的容器。内存小的机器上请保持 `-j 1`。[tests/README.md](tests/README.md) 介绍了测试运行器和它的规则。

`Dockerfile` 的 `test` 目标是测试镜像。它有两个依赖文件里的软件包、`ffmpeg`、`adb` 和 `git`，但没有代码。要构建这个镜像，并在挂载了克隆目录的容器里运行全部套件，在克隆目录里运行下面两行：

```bash
docker build --target test -t nami-dev:local .
docker run --rm -v "$PWD:/app" -w /app nami-dev:local python tests/run_all.py -j 1
```

## 运维

- `ops/backup_db.py` 会生成一份一致的单文件数据库副本。
- `ops/restore_db.py` 会先检查备份，再恢复到单独的位置，绝不会覆盖正在使用的数据库。
- `ops/install_watchdog.sh` 会安装 3 个定时任务：
  - 检查容器心跳。如果机器人没有响应，就告警并重启它。
  - 在 04:15 运行备份。安装时会做第一次备份。
  - 为每一类线上错误建一个 GitHub 议题。启用 `REPORT_BUG_ENABLED` 后，也为她发出的每份缺陷报告建一个。在 `.env` 里设置 `ERROR_ISSUES_REPO` 之后才启用。使用私有仓库。这个任务需要 `gh` 命令，并且 root 已经用它登录。

安装定时任务：

```bash
sudo bash /opt/nami/ops/install_watchdog.sh
```

这些脚本默认代码在 `/opt/nami`，数据在 `/opt/nami/data`，设置在 `/opt/nami/.env`。如果放在别处，安装后请修改 `/etc/cron.d/nami-watchdog`，把你的路径传给脚本。每个脚本的参数可以用 `--help` 查看。

`CHANGELOG.md` 列出每个版本中用户能看到的改动。要把上一个标签之后合并的 PR 加到「Unreleased」一节，在克隆目录里运行：

```bash
python scripts/changelog.py --write
```

不加 `--write` 只打印，不改文件。仓库还没有标签时加 `--since <rev>`。之后提交这个文件。

升级到会修改数据库结构的版本之前，先备份 `data/bot.db`。提交记录会用 `BREAKING: schema` 标出这类版本。

## 参与贡献

先读 [AGENTS.md](AGENTS.md)。它写明了在这个仓库里工作的规则，人和编程助手都适用。内容包括 4 项：测试、提交格式、代码审查，以及代码依赖的规则。

## 许可证

[MIT](LICENSE)
