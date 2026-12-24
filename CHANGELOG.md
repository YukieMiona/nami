# Changelog

This file lists the changes that a person who runs the bot can see. Each version section has the groups Added, Changed and Fixed. A version is a git tag `v0.x.y`. The section "Unreleased" has the changes after the last tag.

To add lines to "Unreleased" from the merged PRs since the last tag, run `python scripts/changelog.py --write`. To make a release, rename "Unreleased" to the version and the date, and add a new empty "Unreleased" section above it.

## Unreleased

### Changed

- Replies: the pause between two bubbles of one reply is longer. The defaults of `SEGMENT_DELAY_MIN` and `SEGMENT_DELAY_MAX` are 1.0 s and 2.5 s (before: 0.5 s and 1.5 s). A value in `.env` still wins.

## v0.1.0 (proposed)

Changes up to 2026-11-27. Before you update to a version that changes the database schema, back up `data/bot.db`.

### Added

- Tools in a reply: web search, page reading, search of the earlier messages of the chat, reminders, bug reports to the owner, and her room.
- Replies: an optional Anthropic model for replies, the reply model as second model, and a deadline for each model call.
- Replies: she sees photos, video messages and shared Bilibili videos before she comments, and she reads polls and posts on X.
- Memory: `/forgetme` with a 10-minute undo; memory recall with embeddings; notes for a later time.
- Persona: feelings, a day plan with her own sleep rhythm, public holidays, a diary, a free-time activity record, and a room.
- Her world: a block world that she visits on her own.
- Proactive: she can write first in the private chat of the owner and choose silence. A Jev gate decides when she joins a group chat.
- Phone: a phone turn through ADB and the Portal app, off by default.
- Control app: the settings table, the inline panel, and a web app (Kotlin/Wasm) with the tabs Status, Chats and Discover, in four locales.
- Logs: log levels, a debug log with topics, a turn ID on each line, and one GitHub issue for each class of production error.
- Tests: `tests/eval/nami_cli.py` shows a reply, a panel page, the state block or a visit without a suite run.

### Changed

- Schema (BREAKING): the tables for the source sender of a memory, felt events and thoughts are new. Back up the database first.
- Replies: she quotes only when it is needed, and she does not send an automatic reaction unless `ACK_REACTION` is set.
- Model calls: the primary model is first for each request, and a time-out or a 503 goes to the next model. `LLMError` is not a `RuntimeError`.
- Privacy: stickers and `/whoami` counts stay in their chat, and texts that name a `/forgetme` member stay out of prompts.
- Embeddings: a backfill step uses one request, and the request has `dimensions`.
- Prompts: each prompt mode has a budget with a fixed drop order.

### Fixed

- Replies: a bubble that repeats the message, a plan note in a bubble, a lost end of a bubble, a quote of an old message.
- Persona: the form of `（笑）` and `(笑)`, the laugh words, and illness comparisons.
- Planner: mood values that are not finite, a night of less than 4 hours of sleep, and a night that ends after 10:00.
- Media: long audio, video frames, and image answers that are not valid.
- World: a loop of refusals in a visit, a missing material, and building from inside her home.
- Panel: the layout of the app on a phone, and the language of the page.
- Memory: user IDs in the profile prompt; profile reads run on the store thread.
