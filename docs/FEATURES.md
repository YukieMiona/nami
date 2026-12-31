# Feature map

This file has one entry for each area of the code. Each entry tells where the feature starts in the code, how a user causes it, the commands that operate or examine it, the suite that tests it, and the pitfalls that we know. Read the entry of the area before you change its code. When you change where a feature starts, a command or a pitfall, change the entry in the same PR.

The commands use `tests/eval/nami_cli.py` ("See what she does, with no suite run" in `AGENTS.md`). Run them in the test image. A suite runs with `python tests/run_all.py -k <suite> -j 1`.

## The parts and their order

```
Telegram ──► handlers ──► decide ──► compose ──► model ──► stream back
                │           (reply?)    (memories, profile,
                ▼                        schedule, mood)
             SQLite ◄── background: memory, summaries, planner,
                         her own messages, her world
```

All SQLite access goes through `Store` (`app/db/`). `ops/import_layers.py` gives the layer of each module.

## area/reply — the reply path

- **Starts at:** `app/handlers/core.py` `_flush()` (one turn for each chat, in `trace.turn("reply")`). The prompt: `app/prompt_builder.py` and `app/persona.py`. The bubbles and the quote: `app/handlers/compose.py`. The model call: `app/llm.py` and `app/reply_model.py`; the models of each use and their providers: `app/providers.py` and `app/model_settings.py` (the page Models of the control app).
- **A user causes it:** a message that mentions her or answers her; in a group also a message that she joins (the pacing of the chat, `chat_pacing`), and one good night to the group in each night (`gates.good_night_free`).
- **Operate:** `python tests/eval/nami_cli.py say "在吗" --answer "在|||怎么了" --json`. With tools: `--set tools_enabled=true --tool 'search_chat:{"query":"x"}'`. The log lines of a turn: `nami_cli.py logs --turn <id> --dir <log folder> --json`.
- **Suites:** `handlers`, `persona`.
- **Pitfalls:**
  - `render_state` and `render_status` in `app/planner.py` must not raise: `compose.py` calls `render_state` for each reply.
  - A bubble that the code drops or cuts needs a log line (2026-11-11: 3 of 4 bubbles were lost with no line).
  - The second model (`REPLY_MODEL_ORDER=second`) gets the reply only when the first fails; the `reply model fallbacks` count tells how often.
  - A bracket goes, because the model writes its plans in one. A price, a date or a time right after a word stays (`_DETAIL_RE` in `app/reply_parse.py`): the whole inside has a known form. Do not turn this around: with a list of what must go, each plan that the list does not know is sent.
  - When the bracket rule leaves nothing of an answer in a group, Jev reads the words between the asides (`compose._second_look`), and two low scores send them. Do not give it an open bracket or a lone monologue: a wider rule sent thoughts in two reviews. Jev must read the exact words that go out, so a link, a masked name or a bracket that is left in them stops it.
  - Find a construct that can hold a separator (a directive, a note in brackets) before the split, with one function for the sent text, the stream and the plan filter. Count nested brackets: a pattern cannot find the pair.
  - Split a text with her words and her directives one time, before any clean-up. A clean-up of the whole text changes the directives too.
  - Check a name or a word in the text that the parse sends, and not only in the text that the model wrote.
  - A rule that compares characters names the forms that it does not fit, for example the rows of a table.
  - A guard that searches the full prompt for a marker can match chat text. Search only the part that the code wrote.
  - Compare a change of the parse with `main` on random answers in which each word is marked as hers or not hers. Hand-made cases missed 4 defects that this comparison found.
  - When a prompt asks for a new form of text, send that form through `parse_reply` first.
  - A check that guards a write sits after the last `await` before that write.
  - A call to Telegram before the model call has a time limit, or runs beside the pause.

### The companion API

- **Starts at:** `app/handlers/companion.py`: an HTTP server on `COMPANION_PORT` that speaks the Anthropic Messages format. An app uses her as a model. The answer comes from `compose_reply`, with `read_context(groups=False)` and `own_tools=False`.
- **A user causes it:** the owner writes in the app.
- **Suites:** `handlers` (`test_companion_*`).
- **Pitfalls:**
  - Do not take one sign as proof of a chat turn. The test button of the app has tools, a notice of the app has the persona, and a summary of a long talk has both. `person_words` needs the mark, the last message and the data block of a turn.
  - The last message is not always the person: the engine of the app can add a reminder after it, or a notice in the first turn after a change of the model (`REMINDER`, `turn_messages`). Try the real app with a changed model too.
  - A gateway that changes the format can join the text blocks of a message. The words of the person then cannot be told from the data of the app: use a Messages route on both sides.
  - The app shows one bubble for each part between blank lines.

## area/chat — messages and access

- **Starts at:** `app/messages.py` (who sent what), `app/access.py` (`chat_allowed`, the cooldown), the routers in `app/handlers/`. A group that becomes a supergroup: `app/group_moves.py`. A group that an owner adds her to: `app/handlers/joins.py`.
- **A user causes it:** each message in an allowed chat (`ALLOWED_CHAT_IDS`, a group that an owner added her to, or `*`).
- **Operate:** `nami_cli.py say` with `--set allowed_chat_ids=-100123`.
- **Suites:** `handlers`, `security`.
- **Pitfalls:**
  - A forwarded message starts no command: `Command` in `app/handlers/commands.py` is the one filter for commands (ruff refuses the one of aiogram).
  - With `ALLOWED_CHAT_IDS=*` there is no list of groups; the code uses the groups with a stored message in the last 30 days (`dm_groups.startup_group_ids`).
  - Read the allowed groups from `ctx.settings.allowed_chat_ids`, not from the environment: it also has the groups that an owner added her to, and the new IDs of supergroups.
  - Telegram keeps the messages that come while she is stopped. `backlog_of` in `app/handlers/core.py` tells them from new ones. A message to her of the last 10 minutes gets an answer (one for all of them in a chat). A group line that is not to her and each older message are context only. Each one has a log line with `catch-up`.
  - A command that waited for the start runs only when it is in `_CATCHUP_COMMANDS`, or in `_SHOWING_COMMANDS` and in a private chat. A new command is dropped until you add it. Put a command that spends, changes, deletes or starts a game in neither set.
  - The time of a message is of the clock of Telegram, and `time.time()` is of the clock of the host. The host can be behind or ahead: compare the two only with a limit in both directions.
  - A turn that is open when she stops is lost: its message is stored, and a stored message gets no answer when Telegram delivers it again.
  - A chat ID can change: Telegram gives a group a new one when it becomes a supergroup. `Store.move_group` moves each table that has a `chat_id`, and each `plans` record whose key starts with the chat ID. If you keep a chat ID in another place (a payload, a file, a setting), move it there too.

## area/persona — persona, tone and feelings

- **Starts at:** `prompts/` (the persona files of each locale), `app/persona.py` (`TONES`), `app/feelings.py` (G28: how a message made her feel, `apply_felt`), `app/her_state.py`.
- **A user causes it:** `/tone`, the tone of a chat in `/panel` or in the control app; a warm or rude message moves her feelings toward that member.
- **Operate:** `nami_cli.py say` with a tone: `--set persona_tone=savage`. The feelings of a chat: `nami_cli.py api "GET /api/chats/-100123"`.
- **Suites:** `persona`, `i18n` (`test_i18n_and_prompt_decoupling`).
- **Pitfalls:** describe a change in its issue first (`AGENTS.md`, "Before you start"). Model-only prompts are in English and end with an `Output language:` line. A tone that an owner sets lasts until 04:00 of her day (`chat_settings.next_4am`).

## area/persona — her evening diary

- **Starts at:** `app/diary_evening.py` `DiaryEvening.tick()` (in the planner loop of `app/main.py`), `day_view()`. The files of the diary: `app/diary.py`.
- **A user causes it:** nobody: one time in the hour before her planned night, the model gets a view of her time and says how much one thing in it moves her; from a limit, its text is her entry. In a talk she writes and reads with the tools `write_diary` and `read_diary`.
- **Operate:** `python tests/eval/own_days.py --days 14 --seed 1` (`diary_hours_before_she_sleeps`, `after_the_diary_entry`).
- **Suites:** `planner`, `link_digest`.
- **Pitfalls:** the diary is hers and no duty. A prompt about it sets no task and no deadline, and asks for no summary and no report. Do not ask the model only if she wants to write: it said yes on each evening, also on an empty one. It says how much one thing moves her (0 to 10), and the code has the limit (`MOVED_ENOUGH`, `MOVED_AGAIN`). The log line of each evening has the two numbers. The view of an evening starts at `updated_at` of the `plans` row of the last answered evening, so write that row with the `now` of the view. The time before 04:00 and the time after it have their own places in the view. Each has at most 5 activities and 6 of her lines (2 for each chat). The row of kind `diary` in `activities` has no text. A new reader of that table needs words for it, and must not add the text of the entry. An entry after midnight is in the file of the next date (`render_days(night=True)`).

## area/proactive — her own messages

- **Starts at:** `app/proactive.py` `ProactiveWorker.tick()` (a task of `app/main.py`), the follow-up loop: `app/follow_up.py` `FollowUpWorker.tick()` (`followup` in `llm_calls`).
- **A user causes it:** nobody: she starts a talk when a chat of `PROACTIVE_CHAT_IDS` is quiet. An owner pauses it for one chat (`chat_settings.set_paused`) in `/panel` or in the control app.
- **Operate:** the counts of today: `nami_cli.py api "GET /api/discover"` (`own_messages`). The decisions: the `DEBUG` topic `proactive` (the gate `own_time`: a visit, a page, her diary or a phone turn runs, and the next tick asks again).
- **Suites:** `proactive`.
- **Pitfalls:** the outcomes are `sent`, `passed` (she chose not to speak), `dropped` (ready, then not sent: the chat moved on, or the send failed) and `failed` (no answer of the model). A note of her thoughts that a member removed with `/forgetme` must stop a message that was built on it. A note that is read in another chat takes the lock and the gates of its home chat.

## area/memory — long-term memory

- **Starts at:** `app/memory.py` (`MemoryWorker`), `app/embedding.py` (the backfill task), `app/db/memories.py` (`store.memories`).
- **A user causes it:** her talk in a chat; `/memories` (an owner asks in a group, the list goes to the private chat of that owner), `/forget_id`, `/forgetme`, `/rememberme`; an owner in the control app (a chat → Memories: search and delete; a chat → Her impressions: `GET /api/chats/<ID>/impressions`).
- **Operate:** `nami_cli.py say` (the memory lines are in the prompt of the output).
- **Suites:** `memory`, `db`.
- **Pitfalls:** rule 1 of `AGENTS.md`: each `Store` read that can send data to a prompt or a user hides the members who used `/forgetme` (`not_opted_out()`); `test_s565_each_store_method_hides_an_opted_out_member` in `test_suite_db.py` tests each public method of `Store` and of its table groups. A backup keeps data that `/forgetme` deleted. A text of one member that is copied into the row of another member needs a row that names its source, or `/forgetme` cannot find the copy. The row of a forward has no source: `without_forgotten_forward` in `app/messages.py` takes the content out before the message is read, and `without_forgotten_pin` does it for a pinned message. `reply_to_name` of a row can be a user ID: show it only through `name_to_show` in `app/names.py`. A read of chat lines for a prompt goes through `Messages.visible` or `Forgetme.drop_lines`; the only exception is the history of the chat itself (`_S565_CHAT_HISTORY` in `test_suite_db.py`). What a filter hides must not depend on how many rows were read. For a new outside service, put the check of who can be read into the function that sends, and not into its callers. A queue that takes the same first rows again needs a skip or a wait for each row. A `/forgetme` check that guards a write or a send comes after the last `await` before it; a check and a write in a `Store.run` job go in one `Store.transaction()`, because the `/forgetme` button runs on the event loop. A fact belongs to the member who said it: `can_retire` in `app/db/memories.py` decides if a row can take the place of another one, and each new merge must ask it. A near copy can say the opposite. So several near copies stay side by side, and a list of facts with a limit for a prompt goes through `copies_last` in `app/db/search.py`.

## area/summary — summaries

- **Starts at:** `app/summaries.py` `maybe_summarize()`, `build_group_digest()`.
- **A user causes it:** a long talk in a group (the summary keeps the prompt short); the digest, when a member opens it from the menu of that group. It does not open in a private chat or in another group.
- **Operate:** `nami_cli.py say` in a group with many lines.
- **Suites:** `memory`, `handlers`.
- **Pitfalls:** the text of a summary is chat text: it goes into `DEBUG` lines only through `trace.text()`. A line of a transcript has the name through `quoted()` in `app/names.py`: a member selects the name, and it can look like a line of another member. For a text that is stored, use `chars=None`, because `/forgetme` finds the whole name, and put `unquoted()` on the answer of the model. A model reads the double quotes of a name as single ones: a test for a name in a text compares the two through `one_quote()`.

## area/media — pictures, video, voice, links

- **Starts at:** `app/media.py` (`describe_photo`), `app/speech.py` (voice to text, text to voice; `synthesize_ja` is her Japanese voice), `app/watch.py` (the video of a link), `app/link_digest.py` (pages; `is_safe_public_url` stops private addresses).
- **A user causes it:** a picture, a sticker, a voice message or a link in a message to her.
- **Operate:** `nami_cli.py say` with the settings of the feature (`--set vision_enabled=true`).
- **Suites:** `media`, `link_digest`.
- **Stickers:** the reply model gets the picture of a static sticker (`batching.look_at_stickers`). A member tells her what a sticker shows, and the tool `remember_sticker` (`app/sticker_note.py`) keeps it: in that chat, or in each chat when an owner said it (with `TOOLS_ENABLED=true`). See it with `nami_cli.py say "..." --sticker PATH=EMOJI=PACK`.
- **Her voice wakes up:** an engine on a computer that sleeps answers 503 with `Retry-After`. Her words then go out at once as text. `late_voice` (`app/voice.py`) asks the engine again for 150 seconds at most, and sends the voice message with no caption. It does not send it when the talk moved on: the log line `Late voice message not sent` has the reason. The voice message has no row of its own: `ChatState.spoken` keeps the ID of her text for it, so an answer or a reaction finds her words. A restart loses that link. A member who gives a reaction to both messages and takes one of them back has no reaction on her line.
- **Pitfalls:** a member decides the size, the shape, the declared length and the number of the files. A file has more ways to ask for memory than a list of checks can name: 60 covers, or video streams that appear late. So each run of ffmpeg and of ffprobe uses `media_command` (`app/clip_frames.py`). The operating system limits it to 256 MB of data, and when the container has no memory left, it ends before the bot. Each input names its `Source`: the demuxers and the protocols that can read it. With no list, the bytes choose the demuxer, and a playlist makes ffmpeg open other addresses. A new format needs an entry there. A caller that reads the error text uses `run_for_errors`, which keeps its end. Hold `FFMPEG_SEM` around each run, also around a probe: 2 runs and the copy of a link fit next to the bot in 1 GB. A contact sheet uses `sheet_filter`. The length from Telegram and the length in a file header can be wrong, and a file can have two sounds. So a speech service gets no file of a member: `own_sound` decodes the first sound, counts its length, and gives an Ogg Opus file. Polling starts a task for each message, so a download that a message starts needs a limit for all chats together (`_STT_SLOTS`, `_TAG_SLOTS`). It also needs one for the chat (`ChatState.sound`): else one chat holds all the places. A background job with a model call uses `cost.background_over_budget`. The colour probe of a picture adds about 14 s before each description. The text in a picture should stay in its own script in the caption.

## area/llm — model calls

- **Starts at:** `app/llm.py` (the client, the fallback and its cooldown, `provider_status()`), `app/reply_model.py` (the second model). Each call is a row of `llm_calls` (`Store.llm.record_call`).
- **A user causes it:** each reply, picture, memory, world visit and other kind.
- **Operate:** the use of today by kind and by model: `nami_cli.py api "GET /api/discover"`; the models: `nami_cli.py api "GET /api/status"`. When the account of the primary or the fallback has no money (`NoMoney` in `app/llm_types.py`), the alert after 3 failed replies (`core._health_alert`) tells each owner to top it up.
- **Suites:** `ops`, `config`.
- **Pitfalls:** rule 4 of `AGENTS.md`: model output is untrusted (`null`, wrong types, `1e999`). A function that calls itself for each level of untrusted JSON must stop at a fixed number of levels (`model_json.MAX_LEVELS`): at the recursion limit, the finalizers and callbacks of the garbage collector fail. A model endpoint can have a request limit. A bench must stay below the limit of your endpoint. The `error` field of a call row can hold a part of a provider message: do not show it. A measurement of what the model chooses must use the model that makes this choice in production. A key and a header with a credential stay with the host that they were given for. `LLMError` is a `RuntimeError`, so `except RuntimeError` also catches an error of the model. A copy of a `SystemPrompt` with `str` loses `stable_chars`, and no error tells it. A server can leave the thoughts of the model in the text of the answer, also with only the closing tag, so a stream that shows its first part at once can show a thought. Each path reads the text of an answer with `ThoughtsInText.words`, and the text of a stream with `so_far` (`app/llm_types.py`).

## area/world — her world and her room

- **Starts at:** `app/world_time.py` `WorldWorker.tick()` and `visit()` (in `trace.turn`), `app/world_gates.py`, `app/world_prompt.py`, `app/world_note.py`, `app/world/`, `app/world_room.py`, `app/room.py`, `app/world_chat.py`. Her phone: `app/phone_time.py` `PhoneWorker.turn()` (in `trace.turn("phone")`; no job starts it yet). The host side of a body in a real world of blocks: `ops/world-body/supervisor.py`, and the body `ops/world-body/body/`. The bot's end of that stream: `app/world_body.py` `Body`, with the checks of each action and each answer in `app/world_body_data.py`. The tool of a model for it, the text of each result and the confirmed effects of a visit: `app/world_body_tool.py` `BodyVisit`. One whole visit of a model to it, with its own prompt and the note: `app/world_body_visit.py` `visit_body`. With `WORLD_BODY_SOCKET` (empty by default), her own visits go there (`BodyWorker`); `nami_cli.py visit --body` does it by hand.
- **A user causes it:** nobody for a visit (her own time); `/world` shows it; a member can ask about it in a talk. An owner looks at her room in the control app (Discover → Her room): `GET /api/room`, drawn by `web-miuix/src/wasmJsMain/kotlin/RoomPage.kt`, which has the shape of each kind of `room.KINDS`.
- **Operate:** the `DEBUG` topic `world` (each action, her note and her goal), and the `DEBUG` topic `phone` (each screen and each action of a phone turn). `tests/eval/nami_cli.py visit` and `phone` run one visit or one phone turn with a fake model.
- **Suites:** `planner`, `handlers`, `world_time` (also the phone, the supervisor of the body and its client).
- **Room privacy:** use `room.shown` before rendering a thing or its support. Reply names and notes belong to the source chat, even after a move. Resolve a group upgrade through `moved_groups`. Only visit words are shared. Only the owner view can show words without a known origin. The `/forgetme` and muted name filters still apply.
- **Pitfalls:** she does one thing of her own at a time (`app/her_record.py`). A new job of her own time does its work in `take`. A visit can stop with no build. `reserve_visit` (`app/world/state.py`) saves the start, the count and the ID of a visit before its first model call. Put a check that can fail with no charge before it, and each action after it. Do not give a visit back. A maintainer reads her own world notes of production only with approval. A reply offers `room_look` and `room_change` only in a turn about her room: a room word of `app/room.py` (`mentions_room`) in the members' own words of the turn (not the chat title or an image description), in the quoted message, or in the last 4 history rows of the last 10 minutes. The `DEBUG` topic `tools` has a line when the topic leaves them out. With `WORLD_BODY_SOCKET`, the land of the world file is not where she goes: a new reader of that file asks `world_facts.real_world`, and then shows only her goal, her wishes, her notes and her times. Test a line that tells her an action: do that action in a world like hers. Three lines that were each correct alone kept her 2 days from one block. When you change an answer of the body, change its shape in `app/world_body_data.py` too: the client makes `unknown` of a field that it does not know, and the visit ends.

## area/config — settings

- **Starts at:** `app/config.py` (`Settings.load`), `app/settings_table.py` (`TABLE`, `apply`), `data/env_override.json` (the overrides).
- **A user causes it:** an owner in `/panel` → "All settings", or in the control app (tab Settings).
- **Operate:** `nami_cli.py tap pnl:tb:111 ...` (the inline pages); `nami_cli.py api "GET /api/settings" 'POST /api/settings/COCOA_ENABLED {"value": true}'`.
- **Suites:** `config`.
- **Pitfalls:** one store for one setting; a setting that waits for a restart is shown as waiting. A new setting of a chat (tone, pacing, pause, language) is a `plans` row: use `app/chat_settings.py`. The callback data of a button names its target with a stable name, and not with a position in a list: a page from before a deploy can come back and change a different setting.

## area/db — database and storage

- **Starts at:** `app/db/store.py` (`Store`), `app/db/schema.py`, `app/db/tables.py` (`TableGroup`: one class for each group of tables, for example `store.thoughts`), `app/db/clock.py` (`store.clock`, the one time source of the rows).
- **A user causes it:** each feature.
- **Operate:** a `Store` in a temporary folder (`nami_cli.py api` makes one for each run).
- **Suites:** `db`, `backup`, `test_q2_restore_integrity`.
- **Pitfalls:** rule 7: migrations are additive and need an approved RFC (`BREAKING: schema`). Catch `sqlite3.Error` only (rule 3). Several writes that belong together go in one `Store.transaction()`. A background task reads the store through `Store.run`. The `/forgetme` test sees only plain public methods of a table group, and not a property or a classmethod. The rows of a database can be in its `-wal`: copy, move and replace the main file and its `-wal` together, or copy through SQLite (`ops/restore_db.py`).

## area/ops and area/deploy — the host, the control app, logs

- **Starts at:** `app/main.py` (the tasks, the start and the stop), `app/control_api.py` (the control app: `GET/POST /api/...`; the app is `web-miuix/`, built into `app/web/miuix/`), `ops/` (watchdog, backup), `deploy.sh`.
- **A user causes it:** an owner opens the control app (the menu button "Panel", or `/panel`); a deploy.
- **The page Activity:** `app/activity.py` keeps the last 200 turns and their steps in memory. A restart empties it.
- **Operate:** `nami_cli.py api "GET /api/status"`; the page: `python tests/eval/app_page.py serve --theme light|dark`, then a picture with headless Chrome. The log lines of one turn: `nami_cli.py logs --turn <id>`.
- **Suites:** `ops`, `config` (the control API: `test_s14` to `test_s17`), `security`.
- **Pitfalls:** each API request needs a valid `initData` of an owner (401 for each failure). No suite runs the app: after each change of `web-miuix/`, run `node tests/eval/app_page_check.mjs` and look at the app. A program that needs Chrome starts it with `openChrome` (`tests/eval/chrome.mjs`): Chrome leaves a temporary folder at each start. A log line of the level `INFO`, `WARN` or `ERROR` has no chat text and no name. A limit of a host or a container is checked by its value in `/sys/fs/cgroup`, and not by the file that sets it. The watchdog restarts only a container with the status `running` that is older than 180 s, or one whose last start failed. Then `State.Error` has a text: `docker stop` does not delete it, and a start that works does. A stopped container has the health `unhealthy` too, and a boot gets it 120 s after the start.

## area/setup — the setup program

- **Starts at:** `app/setup.py` `Setup.run()`. Its texts are the keys `setup_*` in `locales/`. The image has `docker-compose.yml`, which the program copies as its last step.
- **A user causes it:** the line of the README (`python -m app.setup` in the published image). Each good answer goes to `.env` at once, so a second run keeps it.
- **Operate:** `python -m app.setup <folder>` in a terminal. It needs a bot token and a model key.
- **Suites:** `ops` (`test_s58*`: a fake Telegram and a person with a list of answers). `tests/eval/first_page.py` pastes the line of the README in a clean Linux host and does each step; `image.yml` runs it for each new image.
- **Pitfalls:** each person can add a bot to a group at each moment, so an update proves nothing about the person at the terminal. Each link has a new number, and only a message with that number counts; without it the person must type yes. A key that was pressed in a wait must not answer the next question. Telegram applies a change of the privacy mode only to a group that the bot joins after it, so the group step comes after the privacy step and drops older updates. A running bot takes the updates (HTTP 409): stop it before a second run. Docker Compose expands `$` in a value of `.env` with no single quotes, and the bot does not. `data/env_override.json` wins over `.env`: the setup starts from its values, and `save()` removes a setting there that has a new answer. The question to the model has each field of a reply (`LLMClient.ping_reply`): a new field of a reply goes in `LLMClient._payload`, which both use.

## area/tests — the test runner

- **Starts at:** `tests/run_all.py`, `tests/manifest.py`, `tests/offline_guard.py` (no network, no listening socket).
- **Operate:** `python tests/run_all.py -j 1` (25 suites; expect `SUMMARY pass=25 fail=0`).
- **Pitfalls:** a printed `FAIL` or `ERROR` fails a suite also with exit code 0. A test examines behavior, not source text. On a host with a small memory the handlers suite can go over the 90 s limit of the runner. A test must not depend on the clock of the wall: she sleeps. A test double raises the exception type of the library that it replaces; after you narrow a catch, run all suites. A check of the event-loop lag starts its probe before the call that it measures. A test opens no listening socket. A setting that an eval program and `main.py` both use goes through one function.

## area/docs — documents

- **Starts at:** `README.md` (the setup, for a person with no knowledge of servers), `docs/HOWTO.md` (one task in each section), `docs/PRIVACY.md` (which data goes where), and a `_CN.md` of each. `.env.example` is the only list of the settings. `AGENTS.md`, `CHANGELOG.md` and this file are for the people who change the code.
- **Pitfalls:** English documents follow ASD-STE100, Chinese documents follow [Simplified Technical Chinese](https://github.com/mzopedia/simplified-technical-chinese) (its `tools/check.py` must give 0 results at the 必须 level). Change the English and Chinese versions of a document in the same PR.
