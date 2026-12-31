# 操作指南

[English](HOWTO.md) · [回到首页](README_CN.md)

每一节完成一件事。没有特别说明时，命令都在机器人的文件夹里运行（先输入 `cd ~/nami`）。

- [修改一个设置](#修改一个设置)
- [使用代理](#使用代理)
- [启用更多功能](#启用更多功能)
- [限制花费](#限制花费)
- [换一个模型](#换一个模型)
- [改变她的性格](#改变她的性格)
- [打开控制应用](#打开控制应用)
- [在别的应用里和她说话](#在别的应用里和她说话)
- [在服务器上用代码运行她](#在服务器上用代码运行她)
- [备份、恢复和故障后重启](#备份恢复和故障后重启)
- [选择版本](#选择版本)
- [自己构建镜像](#自己构建镜像)
- [不用 Docker 运行](#不用-docker-运行)
- [看懂启动日志](#看懂启动日志)

## 修改一个设置

1. 用文本编辑器打开 `.env` 文件。[`.env.example`](../.env.example) 列出每个设置和它的默认值。
2. 修改这个设置的那一行，没有就加一行。值里有 `$`、`#`、空格或引号时，用单引号括起来。用 UTF-8 编码保存文件。
3. 运行 `docker compose up -d`。

常用的设置可以在 Telegram 里用 `/panel` 修改，不需要文件。在 `/panel` 或控制应用里改过的设置优先于 `.env`，它保存在 `data/env_override.json` 里。如果再运行一次安装程序并给出新的回答，以新的回答为准。

主人可以用自己的 Telegram 账号把她加进群。请先关闭“保持匿名”。新超级群会等 2 秒，确认是否有群升级通知。要取消许可，把她移出群。如果启动时 `OWNER_IDS` 不再包含这位主人，许可也会失效。临时使用 `*` 会保留已有许可，不会新增许可。

如果设置了 `PROACTIVE_CHAT_IDS`，其中至少一个群必须在 `ALLOWED_CHAT_IDS` 里。启动时会先检查这两个名单，再读取自动授权。

要移除 `ALLOWED_CHAT_IDS` 里的一个群，或者一个主人，从设置里删除对应的 ID。Telegram 把群升级为超级群时，群的 ID 会改变：她在新的群里继续工作，`.env` 保留旧 ID。要移除这样的群，删除旧 ID。

数字无效时，她使用默认值，日志里有 `Setting ignored name=<NAME>` 一行。

## 跟随夏令时

安装程序询问时间时，可以改填 IANA 时区名，例如 `Europe/Berlin`。
如果已安装，在控制应用里依次打开“设置”“能力”“时区”。输入框会先填上手机的时区。
如果没有控制应用，在 `.env` 中设置 `TZ_NAME=Europe/Berlin`。然后运行 `docker compose up -d`。只重启不会重新读取 `.env`。
如需保留固定时差，留空 `TZ_NAME`。日志使用独立的时区。

已保存的提醒保留原来的时刻。时钟跳过新提醒的时间时，提醒改用跳时后的首个有效时刻。
同一时间出现两次时，提醒采用符合时限的首次出现时间。

## 使用代理

有两种连接，代理要在两个位置分别设置。

**镜像。** 镜像由 Docker 下载，所以把代理告诉 Docker：

- Windows 和 Mac：Docker Desktop 的 **Settings**、**Resources**、**Proxies**。
- Linux：[Docker 守护进程的代理](https://docs.docker.com/engine/daemon/proxy/)。

**Telegram 和模型。** 这两个连接由机器人发起。安装程序连不上 Telegram 时，会问你代理软件的端口号，并写好设置。自己设置时，在 `.env` 里加这一行：

- 代理软件在同一台 Windows 或 Mac 电脑上：`HTTPS_PROXY=http://host.docker.internal:<端口>`。容器访问不到这台电脑的 `127.0.0.1`。
- 代理软件在同一台 Linux 电脑上：`HTTPS_PROXY=http://172.17.0.1:<端口>`。代理软件还要允许其他电脑连接（在 Clash 里启用「允许局域网」）。
- 代理在另一台主机上：`HTTPS_PROXY=http://<主机>:<端口>`

连接 Telegram 时，代理地址必须以 `http://` 开头。SOCKS 代理和 `ALL_PROXY` 对它无效。把本地服务的名称（例如 `searxng`）写进 `NO_PROXY`。这些请求不经过代理：向量检索、语音、用 SearXNG 的网页搜索和链接预览。

## 启用更多功能

安装后，这些功能是关闭的。启用时，把对应的一行加进 `.env`，再运行 `docker compose up -d`。[`.env.example`](../.env.example) 的注释说明每个功能做什么、花费多少。

| 她可以 | 设置 |
|---|---|
| 群里安静时先开口 | `PROACTIVE_ENABLED=true` |
| 搜索聊天记录；有网页搜索时还能读网页 | `TOOLS_ENABLED=true` |
| 记着以后再提起一件事 | `REMINDERS_ENABLED=true` |
| 写日记 | `DIARY_ENABLED=true` |
| 有自己的房间，还能去一个方块世界 | `ROOM_ENABLED=true`、`WORLD_ENABLED=true` |
| 读 X 上帖子的文字 | `TWEET_TEXT_ENABLED=true` |
| 看群友分享的 Bilibili 视频的开头 | `WATCH_LINKS_ENABLED=true` |
| 空闲时上网看点东西 | `HOBBY_ENABLED=true`，并且要有网页搜索 |

有的功能需要另一个服务。每个文件夹里都有说明。

| 功能 | 设置 | 服务 | 内存上限 |
|---|---|---|---|
| 网页搜索 | `SEARXNG_BASE_URL` | [ops/searxng](../ops/searxng/README_CN.md) | 300 MB |
| 听懂语音消息 | `STT_BASE_URL`、`STT_MODEL` | [ops/sensevoice](../ops/sensevoice/README_CN.md)；第二台电脑用 [ops/faster_whisper](../ops/faster_whisper/README_CN.md)；也可以用在线 API | sensevoice 为 640 MB |
| 按意思查找记忆 | `MEMORY_VECTOR_ENABLED=true`、`EMBEDDING_BASE_URL` | [ops/qwen-embed](../ops/qwen-embed/README_CN.md) | 700 MB |
| 用语音回答（日语） | `VOICE_REPLY_ENABLED=true`、`TTS_JA_BASE_URL` | 有 `/v1/audio/speech` 接口、返回 Opus 或 WAV 的 API | 未测量 |
| 给 `/say` 换一个声音 | `TTS_BASE_URL` | 有 `/v1/audio/speech` 接口的 API。留空时使用微软的 Edge 语音。 | 未测量 |

没有某个服务时，只有对应的功能是关闭的。

群成员和主人都可以用 `/say`。如果文字里有 `MUTED_NAMES` 中的名字，她只发一条提示。
这次请求不调用语音服务，也不占用每天的语音次数。

## 限制花费

她用人民币计算每天的花费，上限是 5 元。默认情况下，达到上限后她会继续，只通知你。要让她在达到上限时停下，这样设置：

```
COST_BUDGET_DAILY=5.0
COST_GATE=on
```

达到上限后，她的回答和语音转文字会停到第二天。她主动发的消息、去方块世界的时间和给新贴纸、新 GIF 写关键词在上限的 70% 就停。剩下的留给回答（`COST_REPLY_RESERVE`）。她的记忆、每日计划、图片描述和她的声音会继续。如果你的模型不是 DeepSeek 的，在 `COST_PRICES` 里写它的价格。她不认识的模型按 DeepSeek Flash 的价格计算。

## 换一个模型

先用 `docker compose down` 让她停下，再运行一次安装程序。在第 5 个问题输入 `n`，然后输入 `other`。模型的 API 必须兼容 OpenAI Chat Completions。

使用多个模型：

- `LLM_FALLBACK_BASE_URL`、`LLM_FALLBACK_MODEL` 和 `LLM_FALLBACK_API_KEY` 设置第二个模型。第一个模型出错或不回答时，由它回答。
- 设置 `REPLY_PROVIDER=anthropic` 和 `ANTHROPIC_API_KEY` 后，别人直接跟她说话时，由 Claude 模型写回复。
- `MODEL_PROVIDERS` 和 `MODEL_USE_REPLY`、`MODEL_USE_BACKGROUND`、`MODEL_USE_WORLD`、`MODEL_USE_VISION` 为每类工作分别设置模型的顺序。控制应用里有一个页面可以修改它们，也可以修改每个服务商的密钥，包括第一个。

每个写回答的模型都会收到聊天文字。

## 改变她的性格

| 内容 | 位置 |
|---|---|
| 她答应哪些名字 | `BOT_NAMES`，用逗号分隔。叫她的 Telegram 名字，她总是会答应。 |
| 她的头像是什么样子，这样她才能谈起它 | `SELF_LOOK`。空着时是一个鲸鱼女孩。 |
| 她的基本脾气 | `PERSONA_TONE`：`normal`、`mild` 或 `savage`；`/panel` 里也可以改 |
| 她的语言 | `BOT_LOCALE`：`en`、`zh`、`zh-tw` 或 `ja`；只改一个聊天时用 `/lang` |
| 她多久主动加入一次聊天 | `INTERJECT_PROBABILITY`；`/panel` 里也可以改 |
| 她是谁 | 文件 `prompts/<语言>/core_persona.txt` 和 `traits_<脾气>.txt` |

每次启动时，她会设置自己的 Telegram 名字和简介。名字跟随语言：`小鲸`（简体中文）、`小鯨`（繁体中文）、`Nami`（英文和日文）。你在 @BotFather 里改的名字会变回来。

使用你自己的提示词文件：

1. 把这个仓库的 [`prompts`](../prompts) 文件夹复制到机器人的文件夹里。修改其中的文件，保留大括号里的词，例如 `{name}`。
2. 新建文件 `docker-compose.override.yml`，内容如下：

   ```yaml
   services:
     nami:
       volumes:
         - ./prompts:/app/prompts:ro
   ```

3. 运行 `docker compose up -d`。以后每次修改文件，运行 `docker compose restart nami`。

## 打开控制应用

控制应用是给主人用的 Telegram Mini App。里面有她的状态、她的聊天和全部设置。Telegram 只从公开的 HTTPS 地址打开它，所以它需要隧道或反向代理。

1. 设置 `PANEL_PORT=8080`（或者另一个空闲端口）和 `PANEL_HOST=0.0.0.0`。不要在 `docker-compose.yml` 里发布这个端口。
2. 在容器的网络里，把隧道接到这个端口。隧道可以是 Cloudflare Tunnel、Tailscale 或反向代理。
3. 设置 `PANEL_URL=https://<你的地址>`，后面不带路径。
4. 运行 `docker compose up -d`。之后 `/panel` 和你与她的私聊里都有打开应用的按钮。

每个请求都必须有 Telegram 的签名，并且来自 `OWNER_IDS` 里的用户。页面本身没有数据。

## 在别的应用里和她说话

她可以在别的应用里充当模型。应用必须支持 Anthropic Messages 格式。已经用 DSH Go 2.3.3 伙伴小屋的完整模式试过。她在那里有你们私聊的记录和记忆。她收不到群里的内容，没有工具，也看不到图片。她主动发的消息仍然只在 Telegram 里。

1. 用 `openssl rand -hex 24` 生成密钥，用 `openssl rand -hex 8` 生成一个随机词。
2. 设置 `COMPANION_PORT=8788`（或者另一个空闲端口）、`COMPANION_KEY=<密钥>` 和 `COMPANION_MARK=<随机词>`。
3. 如果使用 Docker，再设置 `COMPANION_HOST=0.0.0.0`，并且只在这台电脑上发布端口：`127.0.0.1:8788:8788`。
4. 运行 `docker compose up -d`。之后日志里有 `Companion API started` 这一行。
5. 在应用里添加一个模型：格式选 Anthropic，地址填 `http://127.0.0.1:8788`，填入密钥，模型名任意。
6. 在应用里，把随机词放在人设的最前面。这段人设的其他内容她不会读。

这个端口没有加密。从另一台设备连接时，使用 Tailscale 这类 VPN，或者带 HTTPS 的网关。

她只回答你写的话。应用自己发出的请求（例如整理它的记忆、压缩很长的对话）会得到状态码 422。如果没有收到回答，把这句话再发一次。

## 在服务器上用代码运行她

有代码时，用 `deploy.sh` 升级。它先备份，再启动新版本，并等待健康检查。新版本没有通过时，它启动上一个版本。你需要 Docker、`git`、`python3` 和 root 权限。

```bash
git clone https://github.com/YukieMiona/nami.git /opt/nami
cd /opt/nami
docker run -it --rm -u 0 -v "$PWD:/setup" ghcr.io/yukiemiona/nami python -m app.setup
bash deploy.sh
```

升级时先运行 `git pull`，再运行 `bash deploy.sh`。数据留在 `data/` 里。

新版本以退出码 2 停止时，说明某个设置或机器人的代码无效。`deploy.sh` 会显示最后 50 行日志。如果有上一个版本，它会启动上一个版本，并同样以退出码 2 结束。

## 备份、恢复和故障后重启

简单的备份方法：让她停下，复制文件夹，再让她启动。升级前先看提交记录。如果某个版本带有 `BREAKING: schema`，升级前必须备份。

在有代码的服务器上，三个定时任务会做这些事：

```bash
sudo bash /opt/nami/ops/install_watchdog.sh
```

- 一个任务检查她的心跳。容器在运行而心跳停止时，它通知主人并重新启动她。如果是你让她停下的（例如为了复制文件夹），它只通知你。之后由你启动她。如果 docker 启动她时失败，这个任务会再试，运行 `docker compose stop` 之后也会。这时要让她保持停止，运行 `docker compose down`。
- 一个任务每天 04:15 备份，备份在 `/opt/nami/backups` 里。
- 一个任务为每类错误建一个 GitHub 议题。设置 `ERROR_ISSUES_REPO` 之前它是关闭的。使用私有仓库。它需要 `gh` 命令，并且已经用 root 登录。

代码在 `/opt/nami` 时，这些任务才能工作。升级时，更新整个 `ops/` 文件夹。默认目录布局无需手动迁移。

查看 `run/backup.log` 中的警告：

- 如果任务保留 root 权限，检查日志指明的目录。`data` 的所有者需要通行权限，但不能控制部署根目录或 `000 temp`。
- 如果 `data/backups` 归 root，先停止机器人。确认它是真实目录。把目录交给 `data` 的所有者。
- 无法读取的旧文件超过保留期后仍留在原处。先检查文件，再授予 `data` 的所有者读取权限。
- 如果清理旧副本时废件目录空间不足，新备份仍然有效。腾出能再容纳一个副本的空间。如果这个目录在另一块磁盘上，还要多留 200 MB。下次备份时，任务会再次尝试清理。

恢复时，`python3 ops/restore_db.py --help` 显示可用的选项。另选一个 `data` 的所有者能写入的目录。这个程序检查备份，并写到一个新位置。它不覆盖正在使用的数据库。

- 如果有程序打开着目标文件，`--force` 会拒绝替换。SQLite 不能发现所有打开的文件，所以先停止那个程序。
- 用恢复的文件替换 `data/bot.db` 之前，先让她停下。把 `bot.db`、`bot.db-wal` 和 `bot.db-shm` 一起移到另一个文件夹。旧的 `bot.db-wal` 留在新的 `bot.db` 旁边时，新旧数据会混在一起。

## 选择版本

`.env` 里的 `NAMI_IMAGE` 选择镜像：

| 值 | 版本 |
|---|---|
| 空 | 最新的正式版本 |
| `ghcr.io/yukiemiona/nami:0.1.0` | 固定的一个版本 |
| `ghcr.io/yukiemiona/nami:edge` | `main` 的最新代码 |

## 自己构建镜像

只有修改了代码才需要这样做。

**在 GitHub 上构建。** 你的电脑不参与构建。

1. Fork 这个仓库，在 fork 的 **Actions** 标签页里启用工作流。
2. 把修改推送到 fork 的 `main`。工作流 **Image** 会构建 `ghcr.io/<你的用户名>/nami:edge`。
3. 打开新镜像包的设置，把可见性改为公开。
4. 在 `.env` 里设置 `NAMI_IMAGE=ghcr.io/<你的用户名>/nami:edge`，用户名用小写。
5. 运行 `docker compose pull; docker compose up -d`，或者运行 `bash deploy.sh`。

**在你的电脑上构建。** 在克隆的文件夹里运行 `bash deploy.sh --build`（Windows：`docker compose up -d --build`）。以后每次升级也用这个命令。第一次构建在 4 个 CPU 核心的电脑上约需 13 分钟，还需要约 3 GB 可用内存。

构建时从这些服务器下载：

- Docker Hub、PyPI 和 GitHub；
- Debian 和 Ubuntu 的软件源；
- `services.gradle.org`、Gradle 插件门户；
- Maven Central 和 Google 的 Maven 仓库；
- Node.js 和 npm 软件包的服务器；
- `hyperos.mi.com`（字体）。

使用代理时，Docker 和运行命令的 shell 都要设置：`sudo HTTPS_PROXY=http://<主机>:<端口> bash deploy.sh --build`。只有 Docker 设置了代理时，每次查找基础镜像要等约 125 秒。

不带 ffmpeg 的镜像约小 200 MB：`docker compose build --build-arg WITH_FFMPEG=0`。然后运行 `docker compose up -d`。这样她只能看到动态贴纸的缩略图，不能看视频，也听不懂语音消息。`deploy.sh` 不使用这个选项。

## 不用 Docker 运行

你需要 Python 3.15 和仓库的克隆。

1. 把 `.env.example` 复制为 `.env`。设置 `TG_BOT_TOKEN`、`LLM_API_KEY`、`ALLOWED_CHAT_IDS=*`、`DATA_DIR=./data` 和 `LOG_DIR=./data/logs`。
2. 运行你的系统对应的命令。

   Linux 和 Mac：

   ```bash
   python3 -m venv .venv
   . .venv/bin/activate
   pip install -r requirements/requirements.txt -c requirements/requirements-lock.txt
   python -m app.main
   ```

   Windows（PowerShell）：

   ```powershell
   py -3.15 -m venv .venv
   .venv\Scripts\Activate.ps1
   pip install -r requirements/requirements.txt -c requirements/requirements-lock.txt
   python -m app.main
   ```

   如果 PowerShell 不运行 `Activate.ps1`，运行一次 `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`。
3. 在群里发送 `/id`。把 `chat_id` 填入 `ALLOWED_CHAT_IDS`，把你的 `user_id` 填入 `OWNER_IDS`。完成之前，任何把机器人加进去的群都能使用她。
4. 按 Ctrl+C 停止程序，再启动一次。

环境变量优先于 `.env` 里的同名设置。电脑上没有 ffmpeg 时，她只能看到动态贴纸的缩略图，也听不懂语音消息。

## 看懂启动日志

| 日志 | 含义 |
|---|---|
| `Features on=... off=...` | 哪些可选功能在运行 |
| `Setting ignored name=<NAME>` | 这个设置的值无效，她使用默认值 |
| `Privacy mode: still enabled` | 她只看得到叫她的消息 |
| `Configuration error: ...` | 改正这个设置之前，她不会启动 |
| `TG_BOT_TOKEN was refused by Telegram` | 机器人的代码不对 |
| `Ignoring group <id>`、`Ignoring private chat <id>` | 群聊没有主人授权，也不在 `ALLOWED_CHAT_IDS` 里。私聊账号必须在 `OWNER_IDS` 里。 |
| `Batch taken chat=<id> ... direct=True` | 她读了消息，其中有一条在叫她 |
