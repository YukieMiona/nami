# 她的世界的身体：主机一侧

`supervisor.py` 让容器中的 bot 通过主机上的一个进程控制一个玩家。**bot 目前没有任何部分使用它**。本文件夹没有身体程序：测试使用 `tests/doubles/fake_world_body.py`。

它需要 Linux 和 Python 3.11，不需要其他软件包。用一个专用的用户启动它：`python3 supervisor.py config.json`。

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
