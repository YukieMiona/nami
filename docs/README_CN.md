<p><picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/hero-zh-night.webp">
  <img src="images/hero-zh-day.webp" alt="小鲸。白天她浮在水面，夜里她在月光下睡觉" width="100%">
</picture></p>

[English](../README.md)

小鲸（Nami）是个 AI，也是你 Telegram 群里的一员。她有心情，有当天的打算，到点要睡觉。大家聊天她都看着，有时想了想，决定不说话。

她跑在你自己的电脑上，记忆也留在那里。

> **Rin** &nbsp; Mio 上次排练不是讲得挺好的<br>
> **Mio** &nbsp; 明天要上台讲东西，我现在手心都是汗<br>
> **小鲸** &nbsp; 紧张很正常吧，明天几点上台？<br>
> **小鲸** &nbsp; 手心出汗就先去洗把冷水，真的管用。

<sub>小鲸的回答是真的，Mio 和 Rin 是虚构的群友。</sub>

## 她是谁

**她记人。** 谁说过什么，她都分得清。日子久了，她对每个人会有自己的看法。想知道她怎么看你，发 `/whoami`。

**她过日子。** 上面那条水线，就是一天里心情的起伏。好话让它涨，难听的话让它落。夜里她睡觉。

**她会忍住不说。** 多久插一次话由你定。她决定不开口的时候，[控制应用](HOWTO_CN.md#打开控制应用)里能看到原因。

<p><picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/app-zh-dark.webp">
  <img src="images/app-zh-light.webp" alt="控制应用的两页，示例数据：群友带给她的感受，以及她开口和没开口的每一次" width="100%">
</picture></p>

**你可以让她忘记你。** 谁都可以发 `/forgetme`。她会删掉对这个人的记录，以后也不再写新的。

她说中文、英文和日文，看得懂照片和贴纸。[再多装一点](HOWTO_CN.md#启用更多功能)，她还能上网查东西、发语音、写日记。她还有一个方块小世界，可以在里面盖房子。你认真问她，她会告诉你自己是 AI。

## 安装

不懂服务器也能装。先备好三样东西：

- **一台一直开着的电脑**，Windows、Mac 或 Linux 都可以。电脑睡眠时她不能回答。在 Windows 上，打开“设置”“系统”“电源”，把睡眠时间改成“从不”。笔记本电脑要插着电，不要合上盖子。租一台 2 GB 内存的 Linux 服务器也可以。
- **Telegram，和一个你能加人的群**。安装时用的那台电脑上最好也有 Telegram，网页版是 [web.telegram.org](https://web.telegram.org)。
- **一个模型服务的账号**，里面有少量余额。安装程序会告诉你在哪里注册。

### 1. 安装 Docker

Docker 是运行她的程序。打开你的系统对应的部分。

<details>
<summary><b>Windows</b></summary>

1. 下载 [Windows 版 Docker Desktop](https://desktop.docker.com/win/main/amd64/Docker%20Desktop%20Installer.exe)，在「下载」文件夹里打开它。多数电脑用这个就对。如果「设置」→「系统」→「系统信息」里写着「基于 ARM 的处理器」，就从[这个页面](https://docs.docker.com/desktop/setup/install/windows-install/)下载 Arm 版。
2. Windows 询问时点「是」，安装程序的选项都不用改。如果它要求重启，就重启电脑，然后重新打开这个页面，从这里继续。
3. 按 Windows 键，输入 `docker`，打开 **Docker Desktop**。点 **Accept**。登录可以跳过。
4. 等它的窗口显示引擎正在运行。如果它说缺少 WSL 或者 WSL 太旧，按它的提示做，或者参阅[微软的页面](https://learn.microsoft.com/zh-cn/windows/wsl/install)。

</details>

<details>
<summary><b>Mac</b></summary>

下载 Docker Desktop：[Apple 芯片](https://desktop.docker.com/mac/main/arm64/Docker.dmg)或 [Intel 芯片](https://desktop.docker.com/mac/main/amd64/Docker.dmg)。安装并打开它，点 **Accept**。

</details>

<details>
<summary><b>Linux，或者租来的服务器</b></summary>

打开服务器的控制台，服务商的网页上有。用户名是 `root`，密码由服务商给你。如果那里不能粘贴，就在自己的电脑上打开终端（第 2 步），输入 `ssh root@` 和服务器的地址，按回车。如果它问是否继续，输入 `yes`。

一次粘贴一行，每行后面按回车。如果它问密码，就输入密码：输入时屏幕上什么都不显示。

```bash
sudo -i
```

```bash
curl -fsSL https://get.docker.com | sh
```

第二行会输出一两分钟的文字。又能输入时，Docker 就装好了。

</details>

### 2. 打开终端

| 系统 | 方法 |
|---|---|
| Windows | 按 Windows 键，输入 `powershell`，按回车。 |
| Mac | 按 Command 和空格，输入 `terminal`，按回车。 |
| Linux，或者租来的服务器 | 继续用第 1 步的窗口。 |

在终端里粘贴：点鼠标右键。有的窗口是 Ctrl+Shift+V。

### 3. 粘贴这一行

```
cd ~; mkdir nami; cd nami; docker run -it --rm -u 0 -v "${PWD}:/setup" ghcr.io/yukiemiona/nami python -m app.setup; docker compose up -d
```

按回车。Docker 会下载约 180 MB，几分钟里屏幕上都是英文。然后安装程序用你的语言问六个问题：

| 问题 | 你的回答 |
|---|---|
| 1. 语言 | 输入编号。 |
| 2. 机器人 | 在 Telegram 里给 [@BotFather](https://t.me/BotFather) 发送 `/newbot`，把它给你的代码粘贴过来。 |
| 3. 看群消息的许可 | 给 @BotFather 发送 `/setprivacy`，选择你的机器人，选择 **Disable**。 |
| 4. 你的群 | 用手机或电脑打开它给出的链接，选择群。 |
| 5. 模型 | 在 [DeepSeek](https://platform.deepseek.com/api_keys) 新建一个 key，粘贴过来。DeepSeek 是先充值再用，钱用完她就停下。 |
| 6. 时间 | 输入你的钟现在显示几点。 |

安装程序会检查每个答案，不对时告诉你怎么改。你可以中途停下，以后再粘贴同一行，答案都会留着。第二次粘贴时，它会提示文件夹 `nami` 已经存在，这是正常的。

最后 Docker 会启动她，末行有 `Container nami  Started`。

### 4. 跟她打招呼

等一分钟。然后在群里发消息，开头是你的机器人的用户名：

```
@你的机器人用户名 你好
```

在 Windows 和 Mac 上，重启电脑后要打开 Docker Desktop。然后她就会回来。

## 跟她打交道

| 命令 | 谁能用 | 作用 |
|---|---|---|
| `/panel` | 主人 | 她的设置 |
| `/help` | 所有人 | 她能做什么，还有游戏和统计的按钮 |
| `/whoami` | 所有人 | 她对你的印象 |
| `/new` | 所有人 | 开始新话题。她的记忆会留着。 |
| `/forgetme` | 所有人 | 她删掉对你的记录，隐藏从你的消息里记住的事，也不再写新的。10 分钟内发 `/rememberme` 可以恢复。 |
| `/rememberme` | 所有人 | 重新启用记录 |

`/panel` 用来设置她的语气、插话的频率，以及她什么时候先开口。打开和机器人的私聊，点一次 **START**（开始）。这样模型出错时她能告诉你，你也可以在那里和她聊天。

## 出了问题怎么办

改好以后，再粘贴一次第 3 步的那一行。

<details>
<summary><b>安装停住，或者她不回答</b></summary>

| 你看到 | 怎么做 |
|---|---|
| 无法识别 `docker`，或者 command not found | Docker 还没有装好。做第 1 步，然后打开一个新终端。 |
| Cannot connect to the Docker daemon，或者 error during connect | Docker 没有运行。Windows 和 Mac：启动 Docker Desktop，等它显示引擎正在运行。Linux：输入 `systemctl start docker`。 |
| permission denied（Linux） | 输入 `sudo -i`，按回车。 |
| 下载停住，或者安装程序连不上 Telegram | 你的网络挡住了它。参阅[使用代理](HOWTO_CN.md#使用代理)。 |
| 她以前会回答，现在不回答了 | 电脑睡眠了，或者关过机。Windows 和 Mac：启动 Docker Desktop。 |
| 安装程序最后显示了 ✓，但她不回答 | 看她的日志，方法在下面。 |

</details>

<details>
<summary><b>查看她的日志</b></summary>

打开终端（在 Linux 上先输入 `sudo -i`），输入：

```
cd ~/nami
docker compose logs --tail 40 nami
```

| 日志里有 | 怎么做 |
|---|---|
| `Batch taken`，后面没有错误 | 她读到了你的消息。用 `@` 加机器人的用户名叫她。如果她还是不回答，新建一个[议题](https://github.com/YukieMiona/nami/issues)。 |
| `Privacy mode: still enabled` | 再做一次第 3 个问题。然后把她移出群，再加进来。 |
| `Ignoring group` | 把她移出群。关闭群管理员的“保持匿名”。用第 4 个问题里的 Telegram 账号重新加她。 |
| `Primary model refused` 或 `HTTP 401` | 模型的 key 或模型名称不对。[修改答案](#平时怎么用)，在第 5 个问题输入 `n`。 |
| `has no money` 或 `HTTP 402` | 模型的账号里没有钱。去充值。 |
| `Configuration error` 或 `TG_BOT_TOKEN was refused` | 这行会写出一个设置的名字。[修改答案](#平时怎么用)，在对应的问题输入 `n`：`TG_BOT_TOKEN` 是第 2 个，`ALLOWED_CHAT_IDS` 和 `OWNER_IDS` 是第 4 个，`LLM_API_KEY` 是第 5 个。 |
| 别的内容 | 搜索[议题](https://github.com/YukieMiona/nami/issues)，或者新建一个。不要贴出 key 或机器人的代码。 |

</details>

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

想再加一个群，请先关闭“保持匿名”。用你自己的 Telegram 账号把她加进群。要取消许可，把她移出群。

## 隐私

她读到的消息会发给你选择的模型服务，因为回答是由模型写的。存放她记忆的数据库留在你的电脑上。把她加进群时，请告诉群友她会读群消息。哪些数据去了哪里，完整的清单在[隐私](PRIVACY_CN.md)里。

## 文档

| 页面 | 内容 |
|---|---|
| [操作指南](HOWTO_CN.md) | 服务器、代理、更多功能、换性格、备份、自己构建镜像 |
| [隐私](PRIVACY_CN.md) | 哪些数据去了哪里 |
| [`.env.example`](../.env.example) | 每个设置和它的默认值 |
| [更新记录](CHANGELOG.md) | 每个版本改了什么 |
| [AGENTS.md](../AGENTS.md) 和[功能地图](FEATURES.md) | 修改代码：规则，以及每个功能从哪里开始 |

## 许可证

[MIT](../LICENSE)
