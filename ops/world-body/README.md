# The body of her world: the host side

`supervisor.py` lets the bot in its container move one player through one process on the host. `body/` has that process: a Node program that enters a Minecraft server, looks, walks, digs, picks up items, places blocks, builds, crafts and leaves. The client in the bot is `app/world_body.py`. `app/world_body_tool.py` has the tool of a model for it, and the text of each result, and `app/world_body_visit.py` makes one whole visit of a model with it. Her own visits use it when `WORLD_BODY_SOCKET` and `WORLD_BODY_GENERATION` of the bot are set (`.env.example`). **They are empty by default.** The tests of the supervisor and of the client use `tests/doubles/fake_world_body.py`.

The supervisor needs Linux and Python 3.11, and no package. Start it as a user of its own: `python3 supervisor.py config.json`.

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

## The body

It needs Node 22. Install its one package, [mineflayer](https://github.com/PrismarineJS/mineflayer), from the lock file: `cd body && npm ci --ignore-scripts`. The folder then has 547 MB, 510 MB of it the data of all game versions. Then `command` is `["/usr/bin/node", "<path>/body/body.mjs", "<path>/body.json"]`, and `body.json` is `{"host": "127.0.0.1", "port": 25565, "username": "<player>"}`. The default of `host` is 127.0.0.1. With `"keep": "<path>/keep.json"`, she cannot dig the blocks of the buildings: the file is a JSON list of cells, `[[x, y, z], ...]`. List the cells that have a block, and the ground that holds a door, a lantern or a ladder: these fall when it goes. Do not list the air in a room: she can place a thing in an empty place and take it away again. A wrong file starts nothing. There is no password: the server must have `online-mode=false`, so do not make it reachable from the internet.

It speaks the version 26.1. A newer server needs the plugins ViaVersion and ViaBackwards.

| Request | `data` of an `ok`, and the reasons of a `refused` |
|---|---|
| `open` | `at`, `cell` (of her feet), `health`, `food`, `time` (0 to 23999), `hand` and `bag`. `no_server`, `no_answer`, `no_chunks`, `full`, `not_allowed`, `version`, `twice`, `too_soon`, `kicked`, `connection`. |
| `look` `{}` | The same, and `blocks`: at most 40 kinds in sight, each with its nearest cell, a count and `sure`. If the nearest one belongs to a building, the cell is the nearest one that does not, if she sees one. A crafting table is always the nearest one. `more` is the number of other kinds. |
| `walk` `{"x","y","z"}` | The same as `open`. The cell is the one of her feet, in sight and at most 32 blocks away. She breaks and places nothing, and the way goes up 1 block and down 3 at most. `too_far`, `not_loaded`, `not_in_sight`, `no_floor`, `not_safe`, `no_start`, `no_way`. |
| `dig` `{"x","y","z","block"}` | `cell`, `was`, `now`. `block` is the name that the cell must have. `ambiguous`, `not_loaded`, `too_far`, `not_in_sight`, `other_block`, `kept`, `cannot_dig`, `under_her`, `not_safe`, `too_slow`, `not_broken`. |
| `collect` `{}` | The same as `open`, `gained`: names with counts, `left`: at most 40 names, and `more`: the number of other names. She walks to each item in sight that lies 8 blocks away at most, and digs and places nothing. `nothing_near`, `not_reached`, `gone`, `full_bag`, `limit`, `no_confirmation`, or a reason that stopped a walk. |
| `place` `{"x","y","z","block"}` | `cell`, `was`, `now`, and `axis` for a block that has one. `block` is the name of a block in her bag. `ambiguous`, `cannot_place`, `not_in_bag`, `not_loaded`, `too_far`, `not_in_sight`, `not_free`, `covered`, `not_safe`, `window_open`, `no_neighbour`, `too_slow`, `not_in_hand`, `not_placed`. |
| `build` `{"x","y","z","to_x","to_y","to_z","block"}` | `block`, and three counts of cells: `placed`, `had` (they had the block before) and `undone`. The answer has the same data when only a part is done, and when it looked at the cells and placed none. `not_flat`, `too_many`, and the reasons of a place: `ambiguous`, `cannot_place`, `not_in_bag`, `not_loaded`, `too_far`, `not_in_sight`, `not_free`, `covered`, `not_safe`, `window_open`, `no_neighbour`, `too_slow`, `not_in_hand`, `not_placed`. |
| `recipe` `{"item","count"}` | `needs` and `missing`: names with counts, `makes`: the number of items, `table`: `none` (she needs no table), `near` or `missing`. She does nothing. `bad_args`, `ambiguous`, `no_recipe`. |
| `craft` `{"item","count"}` | The same as `open`, `gained` and `used`: names with counts, and `lost`: names. `count` is 1 to 64. The reasons of `recipe`, and `window_open`, `too_slow`, `missing` (with the data of `recipe`), `no_table`, `not_opened`. |

- The server confirms each result. A `walk` that stops on its way is `partial` (`blocked`, `way_changed`, `not_there`) with the place where she is; with no step done, it is `refused`. A `dig` is `ok` when the server sent air or a fluid for the cell after her last hit. If another cause changed the block, it is `refused` with `other_block`. With no word from the server, the answer is `unknown` with `no_confirmation`.
- Her box is 0.6 wide, and she does not stop at once. So a cell with water, lava, fire or another harmful block in it or in the 8 cells around it is `not_safe`, also one level lower. She walks no shore. Ice and slime are no floor. Beside an edge she sneaks, at 1.3 blocks each second. If the server moves her more than 0.7 from the way, or a block changes, she stops with `way_changed`. She cannot prevent a push into a hole.
- A walk starts from a cell that holds her box. In water, or on a block that is no floor, it is `refused` with `no_start`.
- `dig` gives `not_safe` when a fluid touches the block, or when sand, gravel or another loose block is above it: they come into the hole. It also gives `not_safe` when a `pointed_dripstone` is below the block. `under_her` is for each block under her box. If one of these becomes true during the dig, she stops and gives the same reason.
- `collect` is `ok` when the bag gained something and no item that she saw is left. `gained` is the difference of the bag that the server sent, so an item that another player took is not in it. `left` has no counts, because the server does not tell the rest of a stack when only a part fits. `bag` includes the other hand, but `place` takes nothing from it. With an item left, or with nothing gained after a walk, it is `partial`; with nothing gained and no step done, it is `refused`. It goes to 16 items at most. It keeps the last 12 seconds of its time for the end, and calculates 1 second for each cell. Give it 30 seconds or more. After a change on the way, she goes to no other item.
- `place` puts a block only into air: a block replaces a plant or a layer of snow, and the request does not name them. She must see the side of a full block beside the cell, 4.5 blocks away at most. It is `ok` when the server sent the block for the cell and took one from her hand. With only one of the two, the answer is `unknown`: for example, another player took the block that she clicked, and hers went to another cell.
- `place` takes only a block that fills its cell and has one state, or only an `axis` (a log). The axis follows the side that she clicks, and the answer has the one that the server put. So it refuses doors, beds, plants, stairs, slabs, fences, furnaces and carpets, and each block that falls. It also refuses `sponge`, `wet_sponge`, `redstone_block`, `ice` and `magma_block`: they change other cells, melt or burn. `covered` is for her box and each entity, also an item, and a painting 3 blocks away. `not_safe` is for a cactus beside the cell, because it breaks, and for `farmland` or `dirt_path` below it, because they become dirt. `window_open` is for a window that the server opened.
- During a `place` she sneaks. A click on a barrel, a crafting table, a furnace or a note block then places the block and does not use them. A chest or a door is not a full block, so she does not click them.
- `place` can move the item to a slot of her hand, also when it then gives a `refused`. The next `look` has the new `hand`.
- `build` fills the cells between two corners, both included, with one kind of block: a row, a wall or a floor. One of the three lengths must be 1 (`not_flat`), and it has 16 cells at most (`too_many`). She does not walk and does not dig. Each block is one `place` with all its rules, and the next one starts when the server confirmed it. The lowest cells come first, and of these the farthest, because a near block can hide a cell behind it.
- A cell that has the block, that she sees and that `look` reads (or that is in reach) is done, and costs nothing. With such a cell farther away, the reason is `too_far`. So the same `build` again goes on after a `partial`, also in a later visit. A cell that something hides is `not_in_sight`, also when it has the block: a finished row behind its first block, for example. She must see the top of a block to put the next one on it. So a wall with no block at its side gets 2 blocks high from the ground, and 3 when she stands on a block.
- A `build` skips a cell that cannot take a block, and does the others. It ends when a `place` that began is refused, for example with `not_placed`, `not_in_bag` or `too_slow`. It is `ok` with no cell left, `partial` when it placed a block and cells are left, and `refused` when it placed none. `reason` is the one that ended it, or the one of the first cell that it skipped. It starts no block with less than 10.1 seconds left. On a server on the same host, 16 blocks took 0.8 seconds in one run.
- When the server does not confirm one block of a `build`, the answer is `unknown` and has no counts, because `supervisor.py` gives no data with it. The next visit can ask for the same `build`: the blocks that are there count as `had`.
- `craft` makes one recipe of one step, as often as `count` needs it: 5 planks are 2 times 4. It uses the 2x2 field of her bag. If the recipe is larger, it uses a crafting table that she sees, 4.5 blocks away at most. It takes nothing from the other hand.
- The recipes are the ones of 26.1, and the server decides. If the server offers nothing for the items in the field, or another item, the reason is `no_result` or `other_result`, and `offered` has its name. Each recipe has one kind of wood: `craft` does not mix planks. `recipe` gives the recipe that lacks the least. An item that is its own ingredient (a smithing template) is necessary one time only.
- After each click of a `craft`, the server sends all slots. `gained` and `used` are what came out of the field and what left it with the click on the result: a thing that another player gives her at that time is not in them. One case is not told: the bag has almost no room, and she picks up the same item at the moment of that click. Then a part of the result can fall, and `gained` and `lost` do not show it. It is `ok` when that click gave all items and nothing fell. When something moved and she stopped, it is `partial`: also `missing`, `full_bag`, `dropped`, `not_moved`, `window_changed` or `too_slow`.
- At its end, `craft` closes the window. The server then puts the rest of the field in the bag. `lost` has the names of the items that did not come back: they lie on the ground when the bag is full.
- On a server on the same host, 64 sticks take 2 seconds and 64 furnaces 15. `craft` starts with 16 seconds or more, and keeps the last 10 for the end. Give it 30 seconds or more.
- When a visit ends during a `craft`, she closes the window and waits 0.3 seconds at most for the server. After a kick she cannot do that: the items in the field fall on the ground.
- ViaBackwards shows a newer block as an older one. A name that can stand for two blocks has `sure: false`, and `dig`, `place`, `build`, `recipe` and `craft` give `ambiguous`. The list is `body/substitutes.mjs`. It fits a server of 26.4. Make it again for a newer one. `now` and `bag` can have such names too.
- A deadline, a kick, a death, the end of stdin or SIGTERM ends the visit: she stops, leaves the server, and the process ends. A deadline comes 1 second before the one of the frame (a quarter of the time, if that is less).
- An answer has only names of the game: no chat, no sign, no name of a player, no text of the server.

Tests: `npm test` in `body/`. With a changed answer, `WRITE_TRANSCRIPT=1 npm test` writes `test/transcript.jsonl` again, which the Python suite sends through the supervisor. `try.mjs` runs both programs on a throwaway server and asks the server about each result. Its last part, `try_client.py`, makes a visit with the client of the bot, and reads each answer of the run as the bot reads it. After it, `tests/eval/nami_cli.py visit --body` makes a visit with the tool of a model, and the server tells if each effect is true. With `--model`, it then makes a whole visit with a fake model and its note. With a new reason of the body, add its sentence to `WHY`, or to `CLOSED` for `open` in `app/world_body_tool.py`: the Python suite reads the reasons in this file.
