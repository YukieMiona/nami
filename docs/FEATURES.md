# Feature map

This file has one entry for each area of the code. Each entry tells where the feature starts in the code, how a user causes it, the commands that operate or examine it, the suite that tests it, and the pitfalls that we know. Read the entry of the area before you change its code. When you change where a feature starts, a command or a pitfall, change the entry in the same PR.

The commands use `tests/eval/nami_cli.py` ("See what she does, with no suite run" in `AGENTS.md`). Run them in the test image. A suite runs with `python tests/run_all.py -k <suite> -j 1`.

## area/reply — the reply path

- **Starts at:** `app/handlers/core.py` `_flush()` (one turn for each chat, in `trace.turn("reply")`). The prompt: `app/prompt_builder.py` and `app/persona.py`. The bubbles and the quote: `app/handlers/compose.py`. The model call: `app/llm.py` and `app/reply_model.py`; the models of each use and their providers: `app/providers.py` and `app/model_settings.py` (the page Models of the control app).
- **A user causes it:** a message that mentions her or answers her; in a group also a message that she joins (the pacing of the chat, `chat_pacing`), and one good night to the group in each night (`gates.good_night_free`).
- **Operate:** `python tests/eval/nami_cli.py say "在吗" --answer "在|||怎么了" --json`. With tools: `--set tools_enabled=true --tool 'search_chat:{"query":"x"}'`. The log lines of a turn: `nami_cli.py logs --turn <id> --dir <log folder> --json`.
- **Suites:** `handlers`, `persona`.
- **Pitfalls:**
  - `render_state` and `render_status` in `app/planner.py` must not raise: `compose.py` calls `render_state` for each reply.
  - A bubble that the code drops or cuts needs a log line (2026-11-11: 3 of 4 bubbles were lost with no line).
  - The second model (`REPLY_MODEL_ORDER=second`) gets the reply only when the first fails; the `reply model fallbacks` count tells how often.

## area/chat — messages and access

- **Starts at:** `app/messages.py` (who sent what), `app/access.py` (`chat_allowed`, the cooldown), the routers in `app/handlers/`.
- **A user causes it:** each message in an allowed chat (`ALLOWED_CHAT_IDS`, or `*`).
- **Operate:** `nami_cli.py say` with `--set allowed_chat_ids=-100123`.
- **Suites:** `handlers`, `security`.
- **Pitfalls:** with `ALLOWED_CHAT_IDS=*` there is no list of groups; the code uses the groups with a stored message in the last 30 days (`dm_groups.startup_group_ids`).

## area/persona — persona, tone and feelings

- **Starts at:** `prompts/` (the persona files of each locale), `app/persona.py` (`TONES`), `app/feelings.py` (G28: how a message made her feel, `apply_felt`), `app/her_state.py`.
- **A user causes it:** `/tone`, the tone of a chat in `/panel` or in the control app; a warm or rude message moves her feelings toward that member.
- **Operate:** `nami_cli.py say` with a tone: `--set persona_tone=savage`. The feelings of a chat: `nami_cli.py api "GET /api/chats/-100123"`.
- **Suites:** `persona`, `i18n` (`test_i18n_and_prompt_decoupling`).
- **Pitfalls:** describe a change in its issue first (`AGENTS.md`, "Before you start"). Model-only prompts are in English and end with an `Output language:` line. A tone that an owner sets lasts until 04:00 of her day (`chat_settings.next_4am`).

## area/proactive — her own messages

- **Starts at:** `app/proactive.py` `ProactiveWorker.tick()` (a task of `app/main.py`), the follow-up loop: `app/follow_up.py` `FollowUpWorker.tick()` (`followup` in `llm_calls`).
- **A user causes it:** nobody: she starts a talk when a chat of `PROACTIVE_CHAT_IDS` is quiet. An owner pauses it for one chat (`chat_settings.set_paused`) in `/panel` or in the control app.
- **Operate:** the counts of today: `nami_cli.py api "GET /api/discover"` (`own_messages`). The decisions: the `DEBUG` topic `proactive`.
- **Suites:** `proactive`.
- **Pitfalls:** the outcomes are `sent`, `passed` (she chose not to speak), `dropped` (ready, then not sent: the chat moved on, or the send failed) and `failed` (no answer of the model). A note of her thoughts that a member removed with `/forgetme` must stop a message that was built on it.

## area/memory — long-term memory

- **Starts at:** `app/memory.py` (`MemoryWorker`), `app/embedding.py` (the backfill task), `app/db/memories.py` (`store.memories`).
- **A user causes it:** her talk in a chat; `/memories`, `/forget_id`, `/forgetme`, `/rememberme`.
- **Operate:** `nami_cli.py say` (the memory lines are in the prompt of the output).
- **Suites:** `memory`, `db`.
- **Pitfalls:** rule 1 of `AGENTS.md`: each `Store` read that can send data to a prompt or a user hides the members who used `/forgetme` (`not_opted_out()`); `test_s565_each_store_method_hides_an_opted_out_member` in `test_suite_db.py` tests each public method of `Store` and of its table groups. A backup keeps data that `/forgetme` deleted.

## area/summary — summaries

- **Starts at:** `app/summaries.py` `maybe_summarize()`, `build_group_digest()`.
- **A user causes it:** a long talk in a group (the summary keeps the prompt short); the digest for an owner in a private chat.
- **Operate:** `nami_cli.py say` in a group with many lines.
- **Suites:** `memory`, `handlers`.
- **Pitfalls:** the text of a summary is chat text: it goes into `DEBUG` lines only through `trace.text()`.

## area/media — pictures, video, voice, links

- **Starts at:** `app/media.py` (`describe_photo`), `app/speech.py` (voice to text, text to voice; `synthesize_ja` is her Japanese voice), `app/watch.py` (the video of a link), `app/link_digest.py` (pages; `is_safe_public_url` stops private addresses).
- **A user causes it:** a picture, a sticker, a voice message or a link in a message to her.
- **Operate:** `nami_cli.py say` with the settings of the feature (`--set vision_enabled=true`).
- **Suites:** `media`, `link_digest`.
- **Stickers:** the reply model gets the picture of a static sticker (`batching.look_at_stickers`). A member tells her what a sticker shows, and the tool `remember_sticker` (`app/sticker_note.py`) keeps it: in that chat, or in each chat when an owner said it (with `TOOLS_ENABLED=true`). See it with `nami_cli.py say "..." --sticker PATH=EMOJI=PACK`.
- **Pitfalls:** the colour probe of a picture adds about 14 s before each description. The text in a picture should stay in its own script in the caption.

## area/llm — model calls

- **Starts at:** `app/llm.py` (the client, the fallback and its cooldown, `provider_status()`), `app/reply_model.py` (the second model). Each call is a row of `llm_calls` (`Store.llm.record_call`).
- **A user causes it:** each reply, picture, memory, world visit and other kind.
- **Operate:** the use of today by kind and by model: `nami_cli.py api "GET /api/discover"`; the models: `nami_cli.py api "GET /api/status"`.
- **Suites:** `ops`, `config`.
- **Pitfalls:** rule 4 of `AGENTS.md`: model output is untrusted (`null`, wrong types, `1e999`). A model endpoint can have a request limit. A bench must stay below the limit of your endpoint. The `error` field of a call row can hold a part of a provider message: do not show it.

## area/world — her world and her room

- **Starts at:** `app/world_time.py` `WorldWorker.tick()` and `visit()` (in `trace.turn`), `app/world_gates.py`, `app/world_prompt.py`, `app/world_note.py`, `app/world/`, `app/world_room.py`, `app/room.py`, `app/world_chat.py`. Her phone: `app/phone_time.py` `PhoneWorker.turn()` (in `trace.turn("phone")`; no job starts it yet).
- **A user causes it:** nobody for a visit (her own time); `/world` shows it; a member can ask about it in a talk.
- **Operate:** the `DEBUG` topic `world` (each action, her note and her goal), and the `DEBUG` topic `phone` (each screen and each action of a phone turn). `tests/eval/nami_cli.py visit` and `phone` run one visit or one phone turn with a fake model.
- **Suites:** `planner`, `handlers`, `world_time` (also the phone).
- **Pitfalls:** a visit can stop with no build. A maintainer reads her own world notes of production only with approval. A reply offers `room_look` and `room_change` only in a turn about her room: a room word of `app/room.py` (`mentions_room`) in the members' own words of the turn (not the chat title or an image description), in the quoted message, or in the last 4 history rows of the last 10 minutes. The `DEBUG` topic `tools` has a line when the topic leaves them out.

## area/config — settings

- **Starts at:** `app/config.py` (`Settings.load`), `app/settings_table.py` (`TABLE`, `apply`), `data/env_override.json` (the overrides).
- **A user causes it:** an owner in `/panel` → "All settings", or in the control app (tab Settings).
- **Operate:** `nami_cli.py tap pnl:tb:111 ...` (the inline pages); `nami_cli.py api "GET /api/settings" 'POST /api/settings/COCOA_ENABLED {"value": true}'`.
- **Suites:** `config`.
- **Pitfalls:** one store for one setting; a setting that waits for a restart is shown as waiting. A new setting of a chat (tone, pacing, pause, language) is a `plans` row: use `app/chat_settings.py`.

## area/db — database and storage

- **Starts at:** `app/db/store.py` (`Store`), `app/db/schema.py`, `app/db/tables.py` (`TableGroup`: one class for each group of tables, for example `store.thoughts`), `app/db/clock.py` (`store.clock`, the one time source of the rows).
- **A user causes it:** each feature.
- **Operate:** a `Store` in a temporary folder (`nami_cli.py api` makes one for each run).
- **Suites:** `db`, `backup`, `test_q2_restore_integrity`.
- **Pitfalls:** rule 7: migrations are additive and need an approved RFC (`BREAKING: schema`). Catch `sqlite3.Error` only (rule 3). Several writes that belong together go in one `Store.transaction()`.

## area/ops and area/deploy — the host, the control app, logs

- **Starts at:** `app/main.py` (the tasks, the start and the stop), `app/control_api.py` (the control app: `GET/POST /api/...`; the app is `web-miuix/`, built into `app/web/miuix/`), `ops/` (watchdog, backup), `deploy.sh`.
- **A user causes it:** an owner opens the control app (the menu button "Panel", or `/panel`); a deploy.
- **The page Activity:** `app/activity.py` keeps the last 200 turns and their steps in memory. A restart empties it.
- **Operate:** `nami_cli.py api "GET /api/status"`; the page: `python tests/eval/app_page.py serve --theme light|dark`, then a picture with headless Chrome. The log lines of one turn: `nami_cli.py logs --turn <id>`.
- **Suites:** `ops`, `config` (the control API: `test_s14` to `test_s17`), `security`.
- **Pitfalls:** each API request needs a valid `initData` of an owner (401 for each failure). No suite runs the app: after each change of `web-miuix/`, run `node tests/eval/app_page_check.mjs` and look at the app. A log line of the level `INFO`, `WARN` or `ERROR` has no chat text and no name.

## area/tests — the test runner

- **Starts at:** `tests/run_all.py`, `tests/manifest.py`, `tests/offline_guard.py` (no network, no listening socket).
- **Operate:** `python tests/run_all.py -j 1` (25 suites; expect `SUMMARY pass=25 fail=0`).
- **Pitfalls:** a printed `FAIL` or `ERROR` fails a suite also with exit code 0. A test examines behavior, not source text. On a host with a small memory the handlers suite can go over the 90 s limit of the runner.

## area/docs — documents

- **Starts at:** `README.md`, `README_CN.md`, `AGENTS.md`, `CHANGELOG.md`, this file.
- **Pitfalls:** English documents follow ASD-STE100, Chinese documents follow [Simplified Technical Chinese](https://github.com/mzopedia/simplified-technical-chinese) (its `tools/check.py` must give 0 results at the 必须 level). Change the English and Chinese versions of a document in the same PR.
