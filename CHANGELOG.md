# Changelog

This file lists the changes that a person who runs the bot can see. Each version section has the groups Added, Changed and Fixed. A version is a git tag `v0.x.y`. The section "Unreleased" has the changes after the last tag.

To add lines to "Unreleased" from the merged PRs since the last tag, run `python scripts/changelog.py --write`. To make a release, rename "Unreleased" to the version and the date, and add a new empty "Unreleased" section above it.

## Unreleased

## v0.1.0 (2026-12-25)

The first version. Before you update to a version that changes the database schema, back up `data/bot.db`.

### Added

- Setup: one line starts a program that asks for each setting, tests it, and writes the files. An image is published for each version, and `deploy.sh` starts it on a server.
- Voice: she can choose a voice message herself, with the text under it.
- Tools in a reply: web search, page reading, search of the earlier messages of the chat, reminders, bug reports to the owner, and her room.
- Replies: an optional Anthropic model for replies, the reply model as second model, and a deadline for each model call.
- Replies: she sees photos, video messages and shared Bilibili videos before she comments, and she reads polls and posts on X.
- Privacy: `/forgetme` deletes her notes about a member and writes no new ones, with a 10-minute undo. `/rank` and the weekly report do not list that member. `docs/PRIVACY.md` tells what stays and what leaves the computer.
- Memory: memory recall with embeddings; notes for a later time.
- Persona: feelings, a day plan with her own sleep rhythm, public holidays, a diary, a free-time activity record, and a room.
- Her world: a block world that she visits on her own.
- Proactive: she can write first in the private chat of the owner and choose silence. A Jev gate decides when she joins a group chat.
- Phone: a phone turn through ADB and the Portal app, off by default.
- Control app: the settings table, the inline panel, and a web app (Kotlin/Wasm) with the tabs Status, Chats and Discover, in four locales.
- Logs: log levels, a debug log with topics, a turn ID on each line, and one GitHub issue for each class of production error.
- Tests: `tests/eval/nami_cli.py` shows a reply, a panel page, the state block or a visit without a suite run.
