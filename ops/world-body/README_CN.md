# 她的世界的身体：主机一侧

`supervisor.py` 让容器中的 bot 通过主机上的一个进程控制一个玩家。`body/` 是这个进程，用 Node 编写。它进入 Minecraft 服务器，查看、行走、挖掘，然后离开。**bot 目前没有任何部分使用它们**。supervisor 的测试使用 `tests/doubles/fake_world_body.py`。

supervisor 需要 Linux 和 Python 3.11，不需要其他软件包。用一个专用的用户启动它：`python3 supervisor.py config.json`。

| 配置的键 | 值 |
|---|---|
| `socket` | socket 的绝对路径（权限 0660）。让 bot 属于这个 socket 的用户组。它的文件夹必须属于运行 `supervisor.py` 的用户，不得允许同组用户或其他用户写入。只把这个文件夹挂载到容器。 |
| `lock` | 玩家锁文件的绝对路径。把它放在容器看不到的文件夹。 |
| `peer_uid` | 主机看到的 bot 的用户编号。本仓库的镜像使用 10001。 |
| `generation` | 身体进入的世界的名称。如果 `open` 中的名称不同，程序拒绝它。 |
| `command` | 程序启动的唯一命令，格式为列表。第一项是绝对路径。 |
| `life_seconds` | 身体的最长运行时间：1 至 240 秒，默认 240 秒。 |
| `memory_mb` | 身体的常驻内存上限，默认 256。程序每 0.25 秒检查一次，只检查 `command` 的进程。如果用 systemd 启动，用 `MemoryMax` 设置所有进程的硬上限。 |

身体只得到环境变量 `PATH`、`HOME` 和 `LANG`。程序丢弃它的 stderr，因为其中可能有服务器的文字。

只有 supervisor 在运行时，这些上限才有效。如果 supervisor 被强制结束，卡住的身体会留下，每个 `open` 都得到 `busy`。因此，把 supervisor 作为 systemd 服务启动，并保留默认的 `KillMode`。这样 systemd 也会结束身体。

## 帧

每个帧是一行 JSON。发给身体的帧最多 4096 字节，身体发出的帧最多 16384 字节。英文版 `README.md` 有每种帧的例子。帧的字段必须和例子完全相同。

- `deadline_ms` 从帧到达时开始计时，范围是 1 至 60000。
- bot 收到回答后发送下一个帧。`seq` 每次加 1。如果 bot 重复上一行，程序给出相同的回答，身体看不到这次重复。
- `status` 是 `ok`、`refused`（没有执行）、`partial`（执行了一部分）或 `unknown`（可能已执行）。只有 `ok` 的 `reason` 为空。
- 出现 `unknown` 或不合格的帧后，程序关闭这个流。不要再次发送该动作。在下一次访问时查看世界。
- 如果流没有打开，程序的 `refused` 不含访问编号和会话编号。英文版列出了程序给出的原因。客户端必须接受列表之外的原因。
- 身体从 stdin 读取相同的帧，每个帧必须写出一个回答。stdin 结束或收到 SIGTERM 时，身体必须离开服务器并停止。1 秒后它收到 SIGKILL。

## 身体

它需要 Node 22 和一个软件包：mineflayer。用锁文件安装它：`cd body && npm ci --ignore-scripts`。安装后，文件夹占 547 MB。

然后把 `command` 设为 `["/usr/bin/node", "<路径>/body/body.mjs", "<路径>/body.json"]`。`body.json` 的内容是 `{"host": "127.0.0.1", "port": 25565, "username": "<玩家>"}`，`host` 默认为 127.0.0.1。身体不使用密码，服务器必须设置 `online-mode=false`。因此，不要让互联网能访问这个服务器。

它使用 26.1 版协议。更新的服务器需要 ViaVersion 和 ViaBackwards 插件。

英文版 `README.md` 的表格列出了 `open`、`look`、`walk` 和 `dig` 的参数、数据和拒绝原因。

- `walk` 的目标是双脚所在的格子。目标必须在视线内，距离最多 32 格。她不破坏方块，也不放置方块。路线每步最多上 1 格，最多下 3 格。
- 她的身体宽 0.6 格，不能立即停住。如果目标格、周围 8 格或低一层有水、岩浆、火等有害方块，原因是 `not_safe`。她不沿水边行走。冰和粘液块不算地面。在边缘旁，她潜行，速度是每秒 1.3 格。
- 如果服务器把她移离路线超过 0.7 格，或方块改变，她停下，原因是 `way_changed`。她不能防止自己被推入洞中。
- 行走从支撑她身体的格子开始。如果没有这样的格子，原因是 `no_start`。
- 服务器确认每个结果。如果 `walk` 中途停下，状态是 `partial`，数据中有她的位置。如果一步也没有走，状态是 `refused`。
- 在她最后一击后，服务器把格子变为空气或流体，`dig` 才是 `ok`。如果其他原因改变了方块，原因是 `other_block`。如果有流体接触方块，或上方有沙子、沙砾等松散方块，原因是 `not_safe`。如果服务器没有回应，状态是 `unknown`，原因是 `no_confirmation`。
- ViaBackwards 把新方块显示为旧方块。如果一个名称可能代表两种方块，`look` 给出 `sure: false`，`dig` 给出 `ambiguous`。列表在 `body/substitutes.mjs`，适用于 26.4 的服务器。服务器更新后，重新生成列表。`now` 和 `bag` 也可能含有这样的名称。
- 期限、踢出、死亡、stdin 结束或 SIGTERM 会结束访问。她停止动作并离开服务器，然后进程结束。身体的期限比帧的期限早 1 秒。如果总时间的四分之一小于 1 秒，提前量是四分之一。
- 回答只含游戏内的名称，不含聊天、告示牌、玩家名称或服务器的文字。

测试：在 `body/` 中运行 `npm test`。如果回答的内容改变，用 `WRITE_TRANSCRIPT=1 npm test` 重新写入 `test/transcript.jsonl`。Python 测试让这份记录通过 supervisor。`try.mjs` 在一个临时服务器上运行两个程序，并向服务器核对每个结果。
