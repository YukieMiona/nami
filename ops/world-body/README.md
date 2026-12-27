# The body of her world: the host side

`supervisor.py` lets the bot in its container move one player through one process on the host. **No part of the bot uses it now**, and this folder has no body: the tests use `tests/doubles/fake_world_body.py`.

It needs Linux and Python 3.11, and no package. Start it as a user of its own: `python3 supervisor.py config.json`.

| Key of the config | Value |
|---|---|
| `socket` | The absolute path of the socket (mode 0660). Give the bot the group of the socket. Its folder must belong to the user of `supervisor.py`, and must not be writable for the group or for others. Mount only this folder in the container. |
| `lock` | The absolute path of the lock file of the player, in a folder that the container does not see. |
| `peer_uid` | The user of the bot as the host sees it: 10001 for the image of this repository. |
| `generation` | The name of the world that the body goes to. A different name in `open` is refused. |
| `command` | The one command that it starts, as a list. The first item is an absolute path. |
| `life_seconds` | The life of the body: 1 to 240, default 240. |
| `memory_mb` | The resident memory of the body, default 256. It looks each 0.25 seconds, and only at the process of `command`. If you start it with systemd, set `MemoryMax` as the hard limit for all processes. |

The body gets only `PATH`, `HOME` and `LANG` of the environment. Its stderr is dropped, because it can have text of the server.

The limits need a supervisor that runs. If it is killed, a body that hangs stays, and each `open` gets `busy`. So start the supervisor as a systemd service with the default `KillMode`: systemd then ends the body too.

## Frames

Each frame is one line of JSON: at most 4096 bytes to the body, and at most 16384 bytes from it. A frame has exactly these fields.

```
{"v":1,"op":"open","generation":"g1","session":"","visit":"v1","seq":0,"deadline_ms":30000}
{"v":1,"op":"act","generation":"g1","session":"<32 hex>","visit":"v1","seq":1,"deadline_ms":30000,"action":{"name":"look","args":{}}}
{"v":1,"op":"close","generation":"g1","session":"<32 hex>","visit":"v1","seq":2,"deadline_ms":5000}
{"v":1,"generation":"g1","session":"<32 hex>","visit":"v1","seq":1,"status":"ok","reason":"","data":{}}
```

- `deadline_ms` is the time from the arrival of the frame: 1 to 60000.
- The bot sends the next frame after the answer. `seq` goes up by 1. A repeat of the last line gets the same answer, and the body does not see it.
- `status` is `ok`, `refused` (nothing was done), `partial`, or `unknown` (the action possibly was done). `reason` is empty only for `ok`.
- After `unknown`, or after a frame that does not fit, the stream is closed. Do not send the action again: look at the world in the next visit.
- A `refused` from this program for a stream that is not open has no visit and no session: `peer`, `busy`, `frame`, `version`, `sequence`, `generation`, `start`, `deadline`, `died`, `body_frame`, `life`, `memory`, `gone`, `stop`, or the reason of the body. A client must accept a reason that is not in this list.
- The body reads the same frames from stdin and must write one answer for each. At the end of stdin or at SIGTERM, it must leave the server and stop. After 1 second it gets SIGKILL.
