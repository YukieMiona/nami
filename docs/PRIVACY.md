# Privacy

[中文](PRIVACY_CN.md) · [Back to the start page](../README.md)

This page tells which data goes where. It is for the owner, who runs the bot, and for each member of a group with her.

## In short

- She reads each message of her groups, unless privacy mode is on.
- The recent messages go to the AI model in her settings. The model writes her answers.
- What she remembers is in a database on the computer of the owner. The parts that fit a talk go to the model too. The project gets no data.
- The owner can read all data on that computer.

## What leaves the computer after the setup

| To | What | When |
|---|---|---|
| Telegram | her messages | always |
| The AI model (`LLM_BASE_URL`) | the recent messages with the names of the members, her memories and impressions of them, photos, stickers, and pictures from videos | when she reads, answers, remembers or plans |
| The website of a link | a request for its title, as a browser sends | when a member posts a link |
| Microsoft (the Edge voices) | the text after `/say` | when a member sends `/say`. With `TTS_BASE_URL`, the text goes to that service instead. |

## What leaves it only if the owner turns a feature on

| Feature | To | What |
|---|---|---|
| A second model (`LLM_FALLBACK_*`, `REPLY_PROVIDER`, `MODEL_PROVIDERS`) | that company | the same as for the first model |
| Speech to text (`STT_*`) | the speech service | voice messages, audio files, and the sound of videos |
| Her own voice (`TTS_JA_*`) | the speech service, then the AI model | the text that she says, and the text after `/say`. In a chat that is not in Japanese, the AI model gets that text for the translation under the voice message. |
| Memories by meaning (`EMBEDDING_BASE_URL`) | the embedding service | her memories, and the message that she compares with them |
| Web search (`SEARXNG_BASE_URL`) | your SearXNG, the search engines behind it, and the websites that she opens | her search words. Email addresses, handles and most phone numbers are removed first. |
| The backup search (`SEARCH_BACKUP_ENABLED`) | api.keenable.ai, only when SearXNG gives no result | the same search words, and the IP address of your computer. The service logs both with no fixed end date. Its terms let it use the words, also for AI models. |
| Posts on X (`TWEET_TEXT_ENABLED`) | X; with `TWEET_TEXT_FALLBACK_ENABLED` also api.fxtwitter.com | X gets the address of the post. api.fxtwitter.com gets the ID of the post when X gives nothing, only a link, a text that ends with "…", or a post that quotes another post. To find a quoted post, the bot asks t.co (the link service of X) where the last link of the post leads. |
| Videos (`WATCH_LINKS_ENABLED`) | Bilibili, then the AI model and the speech service | a request for the video, then its pictures and its sound |
| The control app (`PANEL_URL`) | the company of your tunnel | what the app shows: her chats, memories and settings, and the names of the members with her impressions of them |
| Another app (`COMPANION_PORT`) | the app that has your key, and a gateway between them if you use one | her answers to what you write there. The app also sends her its own persona, memory and history: she reads only your last words. |
| Error reports (`ERROR_ISSUES_REPO`) | your repository on GitHub | the kind of each error, and the bug reports that she writes in her own words |
| Her body in Minecraft (`WORLD_BODY_SOCKET` with `WORLD_ENABLED`) | the Minecraft server that you choose | the IP address of your computer, her player name, and what she does there. No chat text. |
| Checks by Jev (`JEV_API_KEY`) | TypeSafe | see the next section |

### Jev

With a key, Jev helps her to see when a talk has ended, and if one of her lines repeats an earlier one. It is a service of TypeSafe.

- From a group, it gets the last 8 lines of the members. She sends them after she speaks, and before she joins with no invitation. With `PROACTIVE_JEV_GATE`, she also sends them before she writes first. With her voice on, she can send the message that she answers, to learn if a spoken answer fits. It also gets drafts of her own lines and notes.
- From the private chat of the owner, it gets only her own text. This is a line that is similar to one of her last 10 minutes, or two of her notes about the same topic.
- With `PROACTIVE_DM_FOLLOW_UP`, it also gets the end of that private talk and her draft.
- The name of each speaker becomes `Member1`, `Member2` and so on. Handles, emails and links are replaced. The words of a member who used `/forgetme` are left out. All other text goes as it is written, also a name that a member writes in a message.

Before you set a key, make sure that this service can read the chats.

## What stays on the computer

| What | For how long |
|---|---|
| The newest messages of each chat | the last 400 for each chat (`MESSAGE_RETENTION`), and up to 10% more until the next cleaning |
| Memories and impressions | until their end date, until the owner deletes them, or until a member uses `/forgetme` |
| Summaries of talks | the newest 5,000 |
| Her diary | until the owner deletes the files |
| Logs | they rotate. They have IDs and no chat text, unless the owner turns on the debug log (`DEBUG_TOPICS` or `LOG_LEVEL=DEBUG`): it has chat text for at most 7 days. |
| Backups | on a server with the backup job or `deploy.sh`: the newest 7 copies, and at most 4 older ones from Sundays. A backup can have data that `/forgetme` deleted later. |

## What a member can do

- `/whoami` shows what she thinks of you.
- `/forgetme` deletes her notes about you in every chat, and she writes no new ones. She also hides the memories that came from your messages, and `/rank` and the weekly report do not show you. For 10 minutes, `/rememberme` brings them back.
- `/forgetme` does not delete your messages from the recent chat that she reads. They leave it when newer messages replace them.
- `/forgetme` does not delete a summary or a diary entry that has your name. She does not read it again, but it stays on the computer.
- After your `/forgetme`, when another member forwards a message of yours, she stores only that a message was forwarded. She does not read its words, its picture or its sound. When another member pins a message of yours, she stores the pin without your words. If your account is hidden in forwards, she can find you only by your name.
- `/forgetme` does not change a forward of your message that she stored before. She can still use it.

## Between her chats

What she remembers from one chat stays in that chat, with these exceptions:

- **Her impression of you.** In a chat where she has none yet, she uses the one from a different chat. Her secret note about you stays in its chat.
- **Her diary** (`DIARY_ENABLED`, off by default). In a group, she can read entries that she wrote about the private chat of the owner or about another group on her list. For 36 hours after an evening entry, she also knows in each chat that she wrote in her diary and when, but not what.
- **Her room** (`ROOM_ENABLED`, off by default). All chats share the things and their positions. Names and notes from a reply appear only in that chat. Other chats see the kind of thing. If the source chat is unknown, no chat sees those words. Names and notes from a visit to her world appear in every chat.
  The owner can read names and notes from all sources in the control app. The filters for `/forgetme` and muted names still apply. An older version of the bot can expose these words in other chats.
- **What was said in her other chats** (`SELF_ACROSS_CHATS`, off by default). She then knows what was said in her other groups and in the private chat of the owner.
- **The groups of the owner, in the private chat of the owner** (always on). There, she reads messages of each group where the owner wrote in the last 24 hours. She reads at most 12 for each group, up to the newest message of the owner. The messages of members who used `/forgetme` stay out. Another member with a private chat gets only the names of the groups where that member wrote.
- **What the owner tells her about a sticker.** She knows it in every chat. What another member tells her about a sticker stays in that chat.

She chooses what to bring up. No filter stops her from repeating it: only her instructions do.
