# 小鲸（Nami）

小鲸是住在你的 Telegram 群里的 AI 群友。她会看大家聊天，有话想说时就加入，也会记得每个人。她有自己的一天：有计划，有心情，也要睡觉。

[English](../README.md)

## 把她装起来

你需要：

- 一台一直开着的电脑。她就住在里面，电脑睡眠或者关机时，她不会回答。（Windows：打开「设置」「系统」「电源」，把睡眠时间改成「从不」。）租一台小的 Linux 服务器也可以，例如 Ubuntu 24.04、2 GB 内存；
- Telegram。最好在同一台电脑上也能用。网页版是 [web.telegram.org](https://web.telegram.org)；
- 一点钱，用来付 AI 模型的费用。她靠这个模型思考。

### 1. 安装 Docker

Docker 是她住的盒子。这是最花时间的一步。

**Windows**

1. 下载 [Windows 版 Docker Desktop](https://desktop.docker.com/win/main/amd64/Docker%20Desktop%20Installer.exe)，在「下载」文件夹里打开它。（只有 Arm 处理器的电脑才需要从[这个页面](https://docs.docker.com/desktop/setup/install/windows-install/)下载 Arm 版。）
2. Windows 询问时点「是」，安装程序的选项都不用改。如果它要求重启，就重启电脑，然后重新打开这个页面，从这里继续。
3. 按 Windows 键，输入 `docker`，打开 **Docker Desktop**。点 **Accept**。登录可以跳过。
4. 等它的窗口显示引擎正在运行。如果它说缺少 WSL 或者 WSL 太旧，按它的提示做，或者参阅[微软的页面](https://learn.microsoft.com/zh-cn/windows/wsl/install)。

**Mac**

下载 Docker Desktop：[Apple 芯片](https://desktop.docker.com/mac/main/arm64/Docker.dmg)或 [Intel 芯片](https://desktop.docker.com/mac/main/amd64/Docker.dmg)。安装并打开它，点 **Accept**。

**Linux，或者租来的服务器**

打开服务器的控制台（服务商的网页上有）。一次粘贴一行（点鼠标右键，或者 Ctrl+Shift+V），每行后面按回车。如果它问密码，就输入密码：输入时屏幕上什么都不显示。

如果网页里不能粘贴，就在自己的电脑上打开终端（方法在第 2 步）。输入 `ssh root@` 和服务器的地址（服务商会告诉你），按回车，后面每一步都用这个窗口。

```bash
sudo -i
```

```bash
curl -fsSL https://get.docker.com | sh
```

屏幕上会有许多文字滚动一两分钟。文字停下、又能输入时，Docker 就装好了。

### 2. 打开终端

终端是一个窗口：你输入一行字，按回车，电脑就照做。

- **Windows：** 按 Windows 键（有四个小方块的那个键），输入 `powershell`，按回车。
- **Mac：** 按 Command 和空格，输入 `terminal`，按回车。
- **Linux，或者租来的服务器：** 继续用第 1 步的窗口。

复制这个页面里的一行：点方框最右边的按钮。在终端里粘贴：点鼠标右键。有的窗口是 Ctrl+Shift+V。

### 3. 粘贴这一行，按回车

```
cd ~; mkdir nami; cd nami; docker run -it --rm -u 0 -v "${PWD}:/setup" ghcr.io/yukiemiona/nami python -m app.setup; docker compose up -d
```

Docker 会先下载约 180 MB。几分钟里屏幕上都是英文，等到它让你选语言为止。然后安装程序用你的语言提问，一次只问一件事：

| 它问什么 | 你做什么 |
|---|---|
| 1. 语言 | 输入编号。 |
| 2. 机器人 | 在 Telegram 里给 [@BotFather](https://t.me/BotFather) 发送 `/newbot`，把它给你的代码粘贴过来。 |
| 3. 看群消息的许可 | 给 @BotFather 发送 `/setprivacy`，选择你的机器人，选择 **Disable**。 |
| 4. 你的群 | 打开它给出的链接，选择群。 |
| 5. 模型 | 在 [DeepSeek](https://platform.deepseek.com/api_keys) 新建一个 key，粘贴过来。DeepSeek 是先充值再用，钱用完她就停下。 |
| 6. 时间 | 输入你的钟现在显示几点。 |

每个答案它都会当场检查，不对时会告诉你怎么改。你可以中途停下，以后再粘贴同一行：答案都会留着。第二次粘贴时，会有一行字说文件夹 `nami` 已经存在（在 Windows 上是几行红字，里面有 `already exists`），这是正常的。

最后 Docker 会启动她。看到 `Container nami  Started`，她就快醒了。

### 4. 跟她打招呼

等一分钟。然后在群里发消息。开头是 `@` 加上机器人的用户名，就是以 `bot` 结尾的那个：

```
@你的机器人用户名 你好
```

她会回答你。成功了！

在 Windows 和 Mac 上，电脑重启以后要打开 Docker Desktop。然后她就会回来。

## 出了问题怎么办

改好以后，再粘贴一次第 3 步的那一行。

| 你看到 | 怎么做 |
|---|---|
| 无法识别 `docker`，或者 command not found | Docker 还没有装好。做第 1 步，然后打开一个新终端。 |
| Cannot connect to the Docker daemon，或者 error during connect | Docker 没有运行。Windows 和 Mac：启动 Docker Desktop，等它显示引擎正在运行。Linux：输入 `systemctl start docker`。 |
| permission denied（Linux） | 输入 `sudo -i`，按回车。 |
| 下载停住，或者安装程序连不上 Telegram | 你的网络挡住了它。参阅[使用代理](HOWTO_CN.md#使用代理)。 |
| 她以前会回答，现在不回答了 | 电脑睡眠了，或者关过机。Windows 和 Mac：启动 Docker Desktop。 |
| 安装程序最后显示了 ✓，但她不回答 | 看她的日志，方法在下面。 |

日志写着她做了什么。打开终端（Linux 上先输入 `sudo -i`），然后输入：

```
cd ~/nami
docker compose logs --tail 40 nami
```

| 日志里有 | 怎么做 |
|---|---|
| `Batch taken`，后面没有错误 | 她读到了你的消息。用 `@` 加机器人的名字叫她。如果她还是不回答，新建一个[议题](https://github.com/YukieMiona/nami/issues)。 |
| `Privacy mode: still enabled` | 再做一次第 3 个问题。然后把她移出群，再加进来。 |
| `Ignoring group` | 把她移出群。关闭群管理员的“保持匿名”。用第 4 个问题里的 Telegram 账号重新加她。 |
| `Primary model refused` 或 `HTTP 401` | 模型的 key 或模型名称不对。[修改答案](#平时怎么用)，在第 5 个问题输入 `n`。 |
| `has no money` 或 `HTTP 402` | 模型的账号里没有钱。去充值。 |
| `Configuration error` 或 `TG_BOT_TOKEN was refused` | 这行会写出一个设置的名字。[修改答案](#平时怎么用)，在对应的问题输入 `n`：`TG_BOT_TOKEN` 是第 2 个，`ALLOWED_CHAT_IDS` 和 `OWNER_IDS` 是第 4 个，`LLM_API_KEY` 是第 5 个。 |
| 别的内容 | 搜索[议题](https://github.com/YukieMiona/nami/issues)，或者新建一个。不要贴出 key 或机器人的代码。 |

## 平时怎么用

打开终端。在 Linux 上先输入 `sudo -i`。然后输入 `cd ~/nami`。

| 你想 | 输入 |
|---|---|
| 让她停下 | `docker compose down` |
| 让她启动 | `docker compose up -d` |
| 升级到最新版本 | `docker compose pull; docker compose up -d` |
| 修改答案 | 先输入 `docker compose down`，再粘贴一次第 3 步的那一行。每个问题按回车保留答案，输入 `n` 重做。 |
| 电脑重启后让她回来 | Windows 和 Mac：启动 Docker Desktop。Linux：什么都不用做。她会自己回来。 |
| 备份她的记忆 | 先输入 `docker compose down`，把文件夹 `nami` 复制到安全的位置，再输入 `docker compose up -d` |

她的记忆在你电脑的 `nami/data` 文件夹里，你的答案在 `nami/.env` 文件里。这个文件里有你的密钥，不要发给别人。

想再加一个群，请先关闭“保持匿名”。用你自己的 Telegram 账号把她加进群。新超级群会等 2 秒，确认是否有群升级通知。要取消许可，把她移出群。

在群里可以发送 `/panel`，用来修改她的语气、她说话的多少，以及她什么时候先开口。

打开和机器人的私聊，点一次 **START**（开始）。这样模型出错时她能告诉你，你也可以在那里和她聊天。

## 她会做什么

- 有人跟她说话，她就回答。没人叫她时，她有时也会加入聊天，然后等一段时间才会再加入。
- 她记得大家告诉她的事，对每个人都有印象。
- 她每天有计划和心情，晚上会睡觉。好听的话和难听的话都会改变她的感受。
- 她能看照片和贴纸，也会收藏群里的贴纸。
- 她会说英文、简体中文、繁体中文和日文。
- 她还能搜索网页、用语音回答、写日记，在一个方块小世界里盖房子。这些功能默认关闭。参阅[启用更多功能](HOWTO_CN.md#启用更多功能)。
- 有人真诚地问她时，她会说自己是 AI。

| 命令 | 谁能用 | 作用 |
|---|---|---|
| `/panel` | 主人 | 她的设置 |
| `/help` | 所有人 | 她能做什么，还有游戏和统计的按钮 |
| `/whoami` | 所有人 | 她对你的印象 |
| `/new` | 所有人 | 开始新话题。她的记忆会留着。 |
| `/forgetme` | 所有人 | 她停止记录你，并隐藏从你那里记住的事。10 分钟内可以撤销。 |
| `/rememberme` | 所有人 | 重新启用记录 |

## 哪些内容会离开你的电脑

她读到的消息会发给你选择的 AI 模型，因为回答是由模型写的。存放她记忆的数据库留在你的电脑上。完整的清单在[隐私](PRIVACY_CN.md)里。把她加进群时，告诉群友她会读群消息。

## 更多

| 页面 | 内容 |
|---|---|
| [操作指南](HOWTO_CN.md) | 服务器、代理、更多功能、换性格、备份、自己构建镜像 |
| [隐私](PRIVACY_CN.md) | 哪些数据去了哪里 |
| [`.env.example`](../.env.example) | 每个设置和它的默认值 |
| [更新记录](CHANGELOG.md) | 每个版本改了什么 |
| [AGENTS.md](../AGENTS.md) 和[功能地图](FEATURES.md) | 修改代码：规则，以及每个功能从哪里开始 |

## 许可证

[MIT](../LICENSE)
