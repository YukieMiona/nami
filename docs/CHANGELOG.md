# Changelog

This file lists the changes that a person who runs the bot can see. Each version section has the groups Added, Changed and Fixed. A version is a git tag `v0.x.y`. The section "Unreleased" has the changes after the last tag.

To add lines to "Unreleased" from the merged PRs since the last tag, run `python ops/changelog.py --write`. To make a release, rename "Unreleased" to the version and the date, and add a new empty "Unreleased" section above it.

## Unreleased

## v0.1.1 (2026-12-29)

The database schema did not change. The data works with v0.1.0 and v0.1.1. The [list of all commits](https://github.com/YukieMiona/nami/compare/v0.1.0...v0.1.1) has the details.

### Added

- Chat: an owner who adds her to a group needs no change of the settings (#105). She joins a repeated line after the second member (#132).
- Clock: `TZ_NAME` names a time zone, and her clock follows its summer time (#98).
- Control app: pages for her memories (#35), her room (#39) and her impression of each member (#143), a key for each model provider (#33), and a new order of the settings (#80).
- Links: she reads long posts on X and the posts that they quote, with `TWEET_TEXT_FALLBACK_ENABLED` (#37, #46).
- Search: a second web search when the first one finds nothing, with `SEARCH_BACKUP_ENABLED` (#40). The summary of Wikipedia comes first (#126).
- Voice: her voice comes after the text when the speech engine wakes up (#49).
- Logs: a rule that keeps her silent leaves its reason (#117).
- World: a body for a real Minecraft server (#147 to #159). It is an experiment and off by default.

### Changed

- `PLANNER_TICK_SECONDS` over 1800 is refused at the start (#61).
- A server of the format `anthropic-messages` gets the key as `Authorization: Bearer`, not as `x-api-key` (#72).
- Diary: she writes in the hour before she sleeps (#61), and only when something moved her (#63).
- Free time: she reads articles, not charts and result tables (#34). She does one thing at a time (#67).
- Voice messages need ffmpeg (#140). The image has it. Without Docker, or with an image of your own, make sure that ffmpeg is there.
- The image has Python 3.15 (#74).

### Fixed

- Security: `aiohttp` 3.14.5 replaces 3.10.11, which has 50 published vulnerabilities (#52). ffmpeg opens only the formats that a member can send (#146), with limits for memory and time (#140).
- Privacy: a member who used `/forgetme` stays out of late model calls (#28), forwarded messages, quotes and pins (#47).
- Privacy: a muted name does not show in cards, summaries, plans and `/say` (#103, #111, #112, #120).
- Privacy: a group does not read the memories, the cost and the impressions (#131, #133, #136).
- Privacy: she opens only links from a member or a known source (#99).
- Replies: a price, a date, code and a minus arrive whole (#41, #92, #125, #127). The thoughts of a model do not show (#65).
- Replies: she answers a message that came while she restarted (#66, #145). When a model is slow, the next one gets its turn (#30, #88).
- Memory: a fact stays with the member who told it (#64, #100, #104, #141). One bad memory does not stop the vector index (#29).
- Operation: a restore is exact, and the watchdog leaves a stopped bot (#139). It tells of each outage (#90).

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
