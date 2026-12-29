# Changes to this repo

This file is for all persons and coding agents that change the code. Keep this file about the code. Do not put private deployment data (hosts, IDs, credentials) in the repository.

## Before you start

- If your task has an issue, read it. `docs/CHANGELOG.md` lists the changes of each version that a user can see.
- A fix needs no issue: the section `Why` of the PR tells the reason. Before a larger change, open an issue, so that you do not write code that does not fit. The labels, the `tracking` issues and the task board are for the maintainers.
- Find open work with the labels of the issues. Each open task has one label from `status/now`, `status/next`, `status/later`, `status/blocked` or `needs-owner`. It also has one label from `priority/P1` to `priority/P3`, and `area/*` labels. A `tracking` issue is a list of small items of one area.
- When you start the work on a task issue, change its label to `status/now`.
- If you need an answer from the maintainer, make a new issue with the label `needs-owner`. Write one question and the default that you use until the maintainer answers. Continue the work with the default.
- Before you change persona, feelings, planner or proactive code, describe the change in the issue. The maintainer keeps a record of the decisions about the persona, feelings and agency of Nami, and can tell you which ones apply.
- When a decision about persona, feelings, proactivity or agency is made, write it in the issue in the same turn. Give the preferred option and each deliberate skip. Do not leave it in chat or a handover.
- Before you start a backlog item, search the merged PRs and commits for it. Take only the subset that your brief assigns, and leave the rest for scoped PRs. Treat inherited AI-written code as untrusted.
- Fetch `origin/main` and make your branch from it. Use one branch for each task, and one PR for each branch.

## The flow of one task

The flow has two purposes. A person who talks to her meets as few defects as possible. No private word goes where it does not belong. A step that serves neither one does not belong here.

1. **Understand.** Read the issue, and the entry of the area in `docs/FEATURES.md`. Before you change code that looks wrong, find its reason: `git log -S`, the PR of the commit, and the issue.
2. **Reproduce.** Before you change code, show the behavior with a command. For a reply, use `tests/eval/nami_cli.py say` ("See what she does, with no suite run"). Keep the command and its output. If no command can show it, make the command first, and do not give the task to a second agent before.
3. **Change,** with a test that fails on the code before the change. Run the command of step 2 again, then the suites that the change touches.
4. **Try the real thing one time** when the change touches something that a fake cannot show: a model, a voice, a Telegram client, a web page, a new computer. A voice engine on a slow line, a model over many turns, a phone and a clean installation each had defects while the tests passed. Use synthetic texts, and do the same on `main` as the control. If you did not do it, say so in `Uncertainty`.
5. **Get a review** when "Review and merge" asks for one: most of all, when the change decides who can read, send, delete or enter something. No member reported one of the 9 privacy defects of the first 3 months: reading the code, reviews and property tests found 8 of them.
6. **Stop the class in the same PR.** If the same defect can occur in other code, use the first of these that is possible:
   1. the architecture or a data type makes the mistake impossible, for example one function that each caller must use;
   2. a test or a lint rule stops it;
   3. a line under **Pitfalls** of its area in `docs/FEATURES.md` tells the next person, who reads it in step 1.

   Do not keep a list of lessons in an issue: the next person does not read it.
7. **Look again after the deploy.** Do the thing that was wrong, in the real chat or on the real page. Read the log lines of that turn.

A design decision needs a measurement and not an opinion: make 2 or 3 variants, and run them with the same command on the same day, with `main` as the control (`tests/eval/prompt_compare.py`, `tests/eval/talk_bench.py`). A difference between two runs of the same variant is noise. Do not generalize from a small or changed sample, and judge a bench before you trust its baseline. Before you make a `needs-owner` issue, examine if a run can answer the question. If it can, run it, and give the result with the question.

### Find defects that nobody reports

- **Read what she said.** One time a week, read all that she sent in 7 days, as a member of the group. Look for a repeat, a wrong time, a question about a thing that just ended, and a reply that does not fit. Read the `WARN` and `ERROR` lines of the same days.
- **Read who can reach what.** Before a release, and after each new tool, command or service: list what a member can cause, what leaves the computer, and what `/forgetme` must hide.
- **Do not audit without a question.** An analysis of the code that starts from no symptom and no such list frequently finds defects that no person met. Put such a finding in the `tracking` issue of its area, and fix it when you change that code.

## Run the checks

```bash
ruff check .
python tests/run_all.py -j 1             # 25 suites; expect SUMMARY pass=25 fail=0
python tests/run_all.py -k <suite> -j 1  # one suite
```

- Use the same dependency versions as `requirements/requirements.txt` and `requirements/requirements-dev.txt`. If the test environment has different versions (for example a different aiogram), the tests can pass and production can fail.
- ruff runs before the tests. If you see no `SUMMARY` line, it is possible that ruff failed.
- A printed `FAIL` or `ERROR` marker fails the suite, also with exit code 0.
- If a test gets a result that you know will occur, do not print "failed". Print "unavailable" or an equivalent word.
- On a machine with a small memory, keep `-j 1`.
- The test image is the `test` target of the `Dockerfile`: `docker build --target test -t nami-dev:local .` (`tests/README.md`, "The test image").

## See what she does, with no suite run

`tests/eval/nami_cli.py` gives one reply, the pages of the inline panel, an answer of the control API, or the log lines of one turn. It does not read or write the data of production. It calls no model and no network, except `say --real`: then the reply comes from the model of the environment (`LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` in an env file of mode 600 in a folder from `mktemp -d`, given with `docker run --env-file`). With `--real`, use synthetic texts only, and count the requests, because the endpoint can have a rate limit. Use it before a suite run: to reproduce a reply defect, and to examine a fix.

```bash
python tests/eval/nami_cli.py say "在吗" --answer "在|||怎么了" --json
python tests/eval/nami_cli.py say "之前说的旅行是哪天" --set tools_enabled=true --tool 'search_chat:{"query":"旅行"}' --json
python tests/eval/nami_cli.py logs --turn <id> --dir <log folder> --json
python tests/eval/nami_cli.py tap pnl:tb:111 pnl:tv:111:58818:true pnl:tb:111
```

- `say` runs the reply path of production (`core._flush`) with a fake bot, a fake model and a store in memory. `--answer` is the answer of the fake model. `--note` puts an open note of hers in the chat before the message; the output has the status and the passes of each note after the reply. `say "" --sticker PATH=EMOJI=PACK --tags KEYWORDS` sends a static sticker (a WEBP file); with a text, the message answers that sticker. The output has the bubbles, each request to the model, the offered tools, the log lines, the `DEBUG` lines of all topics and the turn ID. Run it in the test image, because it needs aiogram.
- `tap` gives each callback data of the inline panel to the handler of production (`panel.on_panel_callback`), in the given order. The output has the page, the buttons and the toast of each tap, and the override file after the last tap. The data folder is a temporary folder, and the restart button stops no process. Run it in the test image.
- `api` sends requests to the JSON API of the control app (`app/control_api.py`), in the given order, with an `initData` that is signed for a synthetic bot token: `python tests/eval/nami_cli.py api "GET /api/settings" 'POST /api/settings/COCOA_ENABLED {"value": true}'`. The output has the status and the body of each answer, and the override file. The options `--not-owner`, `--age`, `--bad-signature` and `--no-header` make a request that the API must refuse. Run it in the test image.
- Before a change of `web-miuix/`, read "Rules of a page" in `web-miuix/README.md`. After the change, run `python ops/check_app_ui.py` and look at pictures of the changed pages with the next tool.
- `tests/eval/app_page.py serve` starts the control app with synthetic data and prints an address that has a signed `initData`. The app is the bundle in `app/web/miuix/` (`bash web-miuix/build.sh`, then copy `web-miuix/build/dist/wasmJs/productionExecutable/` there). Open the address in a browser. Look at the app with it after each change of `web-miuix/`. `node tests/eval/app_page_check.mjs` (CI: `.github/workflows/app-page.yml`) fails when the app does not start, when a script throws, and on the touch and form signals. For the app at the size of a phone, with scrolls, use `node tests/eval/app_shots.mjs "<address>" /tmp/tab 400 5000` (Node 22): it writes one picture after the load and one after each scroll, and prints the path.
- `state` gives the 【你现在】 block of the reply prompt (`her_state.render_now`) and the text of `/status` at a time of her clock, with a synthetic day plan and mood in a temporary store: `python tests/eval/nami_cli.py state --at "2026-11-21 03:10" --sleep 01:00-09:00 --mood 0.3`. The output also has `rest`, her state in the slot of that time (`planner.Rest`: `awake`, `busy`, `asleep`, `dozing` or `unknown`), and `own_time`: `waits` or `runs` for a job that she starts herself. It needs no aiogram. Use it before a change of the planner or of her state.
- `visit` runs one visit to her world (`WorldWorker.visit`) with a fake model that asks for the given actions in order, and prints the prompt of the visit and each result that she reads: `python tests/eval/nami_cli.py visit --world <a copy of visits.json> look 'move:{"to": "coal ore"}'`. Keep `terrain.json` beside the copy of `visits.json`. For an old world, give a copy of `world.json` instead. It calls no model. Use it to see a line of her world before a real-model run. With `--body <socket> --generation <name>`, it gives the actions to the body of a running `ops/world-body/supervisor.py`, as the calls of a model, and prints the tool, each text that she reads and the confirmed effects. The actions change that world. Add `--model` for a whole visit with its prompt, a fake model and the note of `--note`, or `--real` for the model of the environment, as `say --real` does.
- `phone` runs one turn on her phone (`PhoneWorker.turn`) with a fake phone and a fake model. The fake phone gives the Portal `state` answers of a JSON file in order, and the fake model asks for the given actions in order. The output has the prompt of the turn, each result that she reads, and each command that the phone got: `python tests/eval/nami_cli.py phone --screens <a JSON list of state answers> 'tap:{"index": 3}' done`. It calls no model and no `adb`. Use it before a change of the phone tools or of the block list.
- `video` gives the note that she reads for one uploaded video (`media.describe_cached`), with a fake bot, a fake vision model and a fake speech service: `python tests/eval/nami_cli.py video --caption "看这个" --heard "三 二 一" --answer "彩条画面"`. The output has each request of the vision model (the prompt and the media parts), the number of speech requests, the note and the log lines. With no clip file, it makes a synthetic clip of 6 seconds with ffmpeg. `--real` uses the vision model of the environment, as `say --real` does. Run it in the test image. Use it before a change of the video description.
- `own` runs her first message in one chat (`ProactiveWorker._tick_chat`) with a fake bot and a fake model that gives `--answer`. The chat has an open note of hers (`--note`, or a synthetic note), a member line of 1 hour before, and each `--activity TEXT=URL` (a page that she read 2 hours before; `say` also takes `--activity`, with `--set hobby_enabled=true`). The output has the sent texts, the prompt and the log lines: `python tests/eval/nami_cli.py own --activity "Team Alpha won.=https://www.example.org/n/1" --answer "Team Alpha won [[link:a1]]"`. It calls no model. Run it in the test image.
- `logs` gives each line that ends with `turn=<id>`, and the flight recorder lines of that turn. It needs only the standard library.
- `tests/eval/own_days.py` runs whole synthetic days of her own time: the loops of her visits, her pages, her evening diary and her first message to the owner, on a simulated clock with a fake model. The output has a timeline and the counts of all days (activities at the same time, model calls a day, the time of the last visit). Run it before and after a change of these jobs: `python tests/eval/own_days.py --seed 1 --json > before.json`, then `--compare before.json after.json`. `--real` uses the model of the environment and stops at `--max-requests`. Run it in the test image.
- When a command cannot run, its output has a `next` field with the next step.
- `--help` of each command lists the options. Use synthetic IDs, names and texts only.

## Tests we accept

- **A test must examine behavior, not source text.** Do not read a `.py` file in a test and search it. Do not assert only that there is a name, or that the name is `callable`.
- **Each new test must fail on the code before your change.** Remove your change, run the test, and make sure that it fails. Read the failure: it counts only when it shows the behavior that you change. Then put your change back. Write in the PR that you did this.
- **Each mutation check must print the focused assertion names and the final exit status.** A suite failure without a focused assertion is inconclusive.
- **Run a mutation check on GitHub as a control run, not as a commit that breaks the code.** Push a branch `try/**` that has the unchanged code and the list `tests/controls.toml` (`tests/README.md`, "Control runs"). Green tells that each removed guard made its named assertions fail, so a red run is always a real failure.
- **If a historical target module no longer exists, map its behavior to the current module before mutation.** Do not mutate a nearby symbol instead.
- **If a guard is in more than one location, make a test for each location.** Remove the guard from one location at a time, and make sure that a test fails each time. Example: the `/forgetme` filter `not_opted_out()` on each memory read path in `app/db/memories.py`.
- A suite with `needs_aiogram=False` in `tests/manifest.py` must not import `app.handlers`.
- **Isolate each handler test.** Use a fresh `chat_id` and `Store`. Reset shared per-chat state and cooldowns, also between bench runs in one process. Add cases around midnight on her clock.
- Run a failure that occurs alone again in the full-suite context before you call it a regression.
- **Add a new test to the suite of its domain.** Do not add one test file for each change. When a PR moves assertions into a suite, delete the old file and its entry in `tests/manifest.py` in the same commit.

## Rules that the code must obey

1. **Privacy filter.** If a `Store` read can send data to a prompt or a user, it must hide the memories from members who used `/forgetme` (`not_opted_out()`). Maintenance reads (counts, dedupe, backfill, removal) must not hide them. The test `test_s565_each_store_method_hides_an_opted_out_member` in `tests/suites/test_suite_db.py` runs each public method of `Store` and of each table group of the `Store` (`TableGroup` in `app/db/tables.py`: `store.thoughts`, `store.felt_events` and the others) against a member who used `/forgetme`, so a new method and a new table group are tested by default. If a new method shows the chat history (the `/forgetme` text tells members that their messages stay in it), add it to `_S565_CHAT_HISTORY` with a reason. If the test cannot run a new method, add a value or a reason in that test.
2. **Do not break the reply path.** `render_state` and `render_status` in `app/planner.py` must not raise an exception. `handlers/compose.py` calls `render_state` when it builds a reply.
3. **Errors.** Each background task or handler has only one `except Exception`, and the code in it logs the error. In the code that it contains, catch only the errors that the code can raise. Include the errors from the library below it:
   - aiogram: `AiogramError` (covers `TelegramAPIError` and `ClientDecodeError`), plus `aiohttp.ClientError`;
   - SQLite: `sqlite3.Error`;
   - httpx: `httpx.HTTPError`;
   - the model client: `LLMError`.

   Use the shared tuple `TELEGRAM_ERRORS` from `app/tg_errors.py`, and flatten it into the `except` (`*TELEGRAM_ERRORS`): a nested tuple raises `TypeError`. Re-raise `CancelledError` at a task boundary. Test that an unexpected error propagates. Prove each claimed caller guard with `grep` output.

   Before you narrow a catch, examine all callers that use it. Make sure that no caller uses the behavior from before your change.
4. **Model output is untrusted input.** JSON from the model can contain `null`, incorrect types, or numbers such as `1e999`, which becomes `inf`. Validate it before you use it.
   Treat model output that you cannot parse as a failure, with a bounded retry. Do not advance a watermark on an empty parse. Judge an empty result by the parsed value. Do not use the string. Return success only after the result is saved. If the tool loop fails, answer normally.
5. **Locale catalogs.** Edit `locales/*.json` as text, and change all four locales (en, zh, zh-tw, ja) in the same PR. Do not use `json.dumps` to write a full catalog again.
6. **Prompts.** Model-only prompts are in English. The last line of each model-only prompt is an `Output language:` line (`prompt_files.with_output_language`). Text that users read lives in the locale catalogs.
7. **Schema.** Migrations are additive (`app/db/schema.py`). Before you change the schema, get an approved RFC issue. Put `BREAKING: schema` in the commit message.
8. **No new external services.** Before you do one of these, get approval from the maintainer:
   - send chat text to a new external service;
   - give a chat-facing model shell, file or host tools.
9. **No personal data.** Use synthetic IDs in tests (for example `-100123`). Do not commit user IDs, group IDs, tokens or nicknames from production.
10. **Import layers.** A module of `app/` imports only from its own layer or a lower layer. The layers and the module of each layer are in `ops/import_layers.py`. Test S41 of `test_suite_ops` runs the check. If you add a module at the top of `app/`, add its rule to `RULES`. Do not add an entry to `ALLOWED` to pass the check. Move the shared code to a lower layer, or send the data through the Store.
11. **Settings fields.** For a new `Settings` field, add its key to `.env.example`. If the panel can set it, add it to `ALLOWED_CONFIG_KEYS`. Keep sentinels such as `0` = unlimited. Check the range at startup on the new image before you deploy.

## Logs

Each log line has one level. The level tells who must read the line.

| Level | Use it for | Chat text |
|---|---|---|
| `ERROR` | A thing failed and a person must examine it: a reply that was lost, data that was not saved, a background task that stopped. | No |
| `WARN` | A thing that was not expected, and the code continued: a fallback, a second try, a slow call (give the time), a reply that was cut. | No |
| `INFO` | What she did. One line for each event: a reply sent, a tool call, a proactive outcome, a start or a stop. | No |
| `DEBUG` | Why the code made a decision: the values that it used (IDs, counts, lengths, scores, limits, the branch), and the text that it had. | Yes (not with `DEBUG_TEXT=false`) |
| `NONE` | Not a level of a line. `LOG_LEVEL=NONE` writes no lines. | — |

- `LOG_LEVEL` (`ERROR`, `WARN`, `INFO`, `DEBUG`, `NONE`) sets the level of stdout and of `app.log`. `errors.log` has `WARN` and `ERROR` lines. `events.log` has the `INFO` lines that `log_event` writes.
- A `DEBUG` line goes through `trace(topic, what, **values)` in `app/trace.py`, into `debug.log`. `DEBUG_TOPICS` selects the topics: `reply`, `sticker`, `tools`, `prompt`, `proactive`, `world` (each action of a visit to her world, her note and her goal), `phone` (each screen and each action of a turn on her phone, and her note), or `all`. `LOG_LEVEL=DEBUG` selects each topic.
- If a value of a `DEBUG` line can be chat text, give it through `trace.text()`. The line then has the text, cut to 400 characters; with `DEBUG_TEXT=false` it has only the length. `/forgetme` does not reach a log, so no line of `debug.log` and its rotated copies stays longer than 7 days: `debug.log` rotates when its first line is 1 day old, and a rotated copy is deleted when its first line is 7 days old (`trace.enforce_age`, at the start and every 10 minutes, also with no topic on).
- Turn ID: a reply, a proactive tick, a visit, a hobby run, an evening diary and a planner tick each run in `trace.turn(kind)` (in `app/trace.py`). Each log line that the code writes inside a turn, at each level, ends with `turn=<id>` (8 hex characters). A task that a turn starts has the ID of that turn. A line outside a turn has no `turn=`. To find all lines of one reply, search the logs for its `turn=` value. A new kind of turn must open `trace.turn(kind)` where it starts.
- Flight recorder: `trace()` puts each line in a buffer of 200 lines in memory, for each topic, also when `DEBUG_TOPICS` does not select the topic. The buffer never has chat text: it keeps a value that is given through `trace.text()` as its length only, with any `DEBUG_TEXT`. When a line of the level `ERROR` is written, the buffer lines of the same turn go to `errors.log` as `WARN` lines that start with `recorder:`, and leave the buffer. With no turn, the 50 newest lines go. The recorder writes one dump for each turn and one dump in 60 seconds. With `LOG_LEVEL=NONE` the buffer is off.
- Activity: a turn of the kind `reply` or `proactive` also gives a summary in `app/activity.py`. The page Activity of the control app shows the last 200 summaries, from memory. Each `trace()` line with `stage=`, `verdict=` and `rule=` is a step of it, with any `DEBUG_TOPICS`. A name of a step must be a stable ID (`[a-z][a-z0-9_]*`): another value shows as `other`. So give a decision of the reply path to `note_decision()` with no `tracing()` test around it.
- In production, set `DEBUG_TEXT=false` (2026-11-15). Read the metadata of the lines only. Set `DEBUG_TEXT=true` for one test that needs chat text, then set it to `false` again.
- A line of the level `INFO`, `WARN` or `ERROR` must not have chat text, a display name, a prompt or an answer of the model. It can have a chat ID, a user ID and a message ID.
- No line has a secret. The formatter removes tokens; do not rely on it.
- If the code drops, cuts or changes a thing that she wanted to send, write a line for it. A silent decision cannot be found later (2026-11-11: 3 of 4 bubbles were not sent, and no line told this).
- Write a line as `Subject verb key=value key=value`, in English, on one line. Give the value, not a word for it ("took 258 ms", not "slow").
- For an exception, log the type of the exception. Log the message of the exception only when it cannot hold chat text.
- A line that a test expects must not have the words `FAIL` or `ERROR` (the test runner reads them as a failure).
- Add a topic to `trace.TOPICS` only with a line for it in this section and in `.env.example`.
- Before you answer from logs, state the period that they cover (since the last restart) and what they omit. Check message intake apart from reply lines. Read the stage timestamps before you blame a delay. After a gap of hours, check the logs first.

Lines from before 2026-11-11 do not obey all of these rules (some are in Chinese, some have a wrong level). Correct a line when you change the code near it.

## Documentation

- Write English docs to the ASD-STE100 rules where they apply:
  - one instruction in each sentence, and imperative steps;
  - the condition before the instruction;
  - only `can` and `must` as modals, and no contractions;
  - no vague or subjective words.
- Write Chinese docs to the rules of [Simplified Technical Chinese](https://github.com/mzopedia/simplified-technical-chinese). Its `tools/check.py` must give 0 results at the 必须 level.
- If the code has a value, write the value. For example, write "27 seconds with the defaults", not "a short time".
- Change the English and Chinese versions of a document in the same PR.
- `README.md` is for a person who has no knowledge of servers: a line to copy, what the person sees, and what to do when it fails. Each other task goes to `docs/HOWTO.md`. A setting is explained in `.env.example` only.
- When you change the setup or the README, test it as a new person: give an agent only the README and the screen of the setup program, and find the first line where it stops.
- Technical terms: the English docs use these words with their software meaning, as STE technical nouns (TN) and technical verbs (TV). They are not in the STE dictionary, or the dictionary gives them a different meaning.
  - TN: alert, allow list, backup, bot, branch, call, case (test case), catalog, chat, coding agent, commit, container, critical suite, cron job, database, deploy root, exception, file, folder, hook, image, impression, job, label, link, log, member, mention, memory, option, plan, process, profile, program, project, prompt, release, request, review, rule, sandbox, schema, secret, service, setting, suite, summary, token, variable, watchdog. The feeling names warm, teasing, rude and hurt are also TN.
  - `label` and `project` are the GitHub features of the same names. The task board uses them (the labels `status/now` and `needs-owner`). The STE dictionary has no word for them.
  - Names of software and standards are not checked: Conventional Commits, Simplified Technical Chinese, Telegram.
  - TV: back up, build, call, catch, clone, commit, deploy, fail, import, join (a group), load, log, mention, merge, narrow (a catch), pass, raise, restore, run, search, skip.
  - The vocabulary was checked against the ASD-STE100 Issue 9 dictionary (Part 2).

## Commits and pull requests

- Use Conventional Commits: a subject of 72 characters or less (`ops/check_pr_body.py` examines the title of the PR, which becomes the subject). If the change has an issue, put `Refs #<issue>` in the body, and put `Fixes #<issue>` in the PR body and in the commit that completes the task: the merge then closes the issue. Do not refer to an issue that a public reader cannot open: write the reason in the PR. If a change breaks behavior that was correct before the change, put `!` in the subject and tell what breaks.
- PR body: the sections `Why`, `What`, `Reproduction` (the command that shows the behavior, and its output before and after the change; or `Not applicable:` with the reason), `Verification` (the commands and their `SUMMARY` lines, with the failed run on the code before the change), and `Uncertainty`.
- Each fact in a PR body or handover must refer to a line, a test or a command output. Do not write "all clean", and do not give a score to your work.
- In `Verification`, list the suites that you ran with their `SUMMARY` lines, and the suites that you did not run. Do not write that a PR is ready. The maintainer decides the merge and the deploy.
- Do not tag a release before a deployment from scratch that follows only the README passes on clean Linux and Windows. Until then, ship an experimental pre-release (`v0.1.0-rc1`). It gives no image `latest`: for the test of the installation, set `NAMI_IMAGE` to its version. After the first image of a repository, make its package on ghcr.io public (one time, in the settings of the package). Keep deploy logs out of `docs/CHANGELOG.md`, and write that file at release.

### Write for a public reader

Write each text as if the repository is public. A PR, a commit message and an issue comment are read by people who do not know this project and by the maintainer some months later. A text that a model wrote and nobody edited is long, lists the diff and says little. Reviewers then spend more time on it than the change needs.

- Start the PR body with 1 to 3 sentences: what changes for her or for the owner, and why. A reader can stop after these sentences.
- In `What`, give the decisions: a trade-off, a value that you chose, a change of behavior, a part that is not obvious. Do not list each changed file or function. The diff has them.
- Keep the text outside `<details>` blocks and code blocks at 3,000 characters or less. Put long command output, bench tables and lists in `<details><summary>…</summary>…</details>`. `ops/check_pr_body.py` refuses a longer body.
- Do not write a private detail: a home or workspace path, a host name, a tailnet address, a device model, a personal app that the code does not need, or a name from production. Write "the test phone", "the deploy root". `ops/check_pr_body.py` refuses the paths and addresses that it can find.
- Do not use filler: "This PR adds…", "comprehensive", "robust", "seamless", "leverage", "ensures that", "in summary". Write the thing itself.
- Do not repeat the same text in the commit message, the PR body and the issue. The commit message has the reason and the change in a few lines. The PR body adds the evidence. The issue gets one line with the PR number.
- In an issue, write one comment for each result or decision. Do not write a running log of the work. Change a label to show the state.
- Write the rule and its reason, with the issue number if there is one. Do not attribute a rule to a person, and do not quote the maintainer. Personal preferences and private context stay out of the repository. `ops/check_pr_body.py` and test S46 of `test_suite_ops` refuse the common forms of an attribution.
- Keep the AI attribution: the `Co-Authored-By` line in each commit and the `Generated with` line at the end of each PR body.
- Do not reformat files you did not change.

## Review and merge

A PR merges only when all of these conditions are correct:
1. If the PR changes privacy, sending (also the parse of a reply, which decides what goes out), data deletion, sign-in, the schema, a secret or the CI, an independent review covers **the last commit of the PR**. The reviewer is a model other than the model of the author. After a new push, get a new review. Other PRs need no review.
2. ruff passes, and each suite that the PR changes or that tests the changed code passes on the PR merged into the last commit of `main`. List the suites and their `SUMMARY` lines in the PR body. If the merge has a conflict, resolve it first: a run on `main` alone does not count.
3. `python ops/check_pr_body.py --pr <number>` gives `PR body: 5 sections present`.

Before each deploy, run the full suite once on the `main` commit that you deploy (`SUMMARY pass=25 fail=0`). If a suite fails, do not deploy. Fix the failure or revert the PR that caused it, then run the full suite again. The workflow `Tests` also runs all suites for each PR.

Answer each review comment on a PR before the merge, and resolve it. Use one of these answers: "Done in <commit>", "Accepted: <reason>", or "On #<issue>". If a finding does not block the merge, write one line with the PR number in the `tracking` issue of its area, and answer "On #<tracking issue>". When someone starts an item of a `tracking` issue, that item gets its own issue.

Keep the progress of a backlog issue in one status comment that you edit. Add a separate comment only for a result or a decision.

Merges are squash merges with `--match-head-commit`. Only the maintainer, or an agent with approval from the maintainer, merges or deploys.

## Folders

Put a new file only in a folder that this section gives. If a new file has no folder in this section, put it in the nearest folder, and give the path and the reason in the PR.

### The repository

| Path | Contents |
|---|---|
| `app/` | The bot. `app/db/` has the store and the schema. `app/handlers/` has the Telegram handlers. `app/data/` has the data files that the bot reads (the holiday calendars). `app/web/miuix/` gets the bundle of the control app at an image build (not committed). |
| `locales/` | The text that users read: one catalog for each locale. |
| `docs/` | `HOWTO.md` and `PRIVACY.md` for the owner of a bot, each with a `_CN.md`. `README_CN.md`: the first page in Chinese. `images/`: the pictures of the two first pages (synthetic data). `CHANGELOG.md`: the changes of each version. `FEATURES.md`: the feature map, one entry for each area of the code. |
| `web-miuix/` | The control app with the miuix library (Kotlin, Compose Multiplatform, `wasmJs`). The `miuix` stage of the `Dockerfile` builds it with `build.sh` into `app/web/miuix/`; the output is not committed. |
| `prompts/` | The persona files and the prompt files. |
| `ops/` | The watchdog, backup and restore programs, `changelog.py`, and the other programs for operation and maintenance. One folder for each optional service: `faster_whisper`, `qwen-embed`, `searxng`, `sensevoice`, `world-body` (no job of the bot calls its client `app/world_body.py` now; `body/` is a Node program with its own tests, `.github/workflows/world-body.yml`). |
| `requirements/` | The Python packages: `requirements.txt` (the bot), `requirements-dev.txt` (the tests) and `requirements-lock.txt` (each exact version). |
| `tests/` | The test runner. `tests/suites/` has the suites. `tests/manifest.py` lists them. `tests/controls.py` runs the controls. `tests/eval/` has the evaluation programs that call a real model, the prompt comparison (`prompt_compare.py`) and the tools for agents (`nami_cli.py`, and `app_page.py` for the page of the control app). |
| `.github/`, `.githooks/` | The workflows (`ci.yml` runs ruff and all suites for each PR and for `main`; `checks.yml` examines the text of a PR; `controls.yml` runs the controls of a branch `try/**`), the issue and PR templates, and the git hooks that look for private data and keys: `pre-commit` reads the staged change, `pre-push` reads all that a push sends. To turn them on, run `git config core.hooksPath "$(git rev-parse --show-toplevel)/.githooks"` one time, in a clone that stays on `main`. With a relative path, a branch from before the hook is pushed with no check. To use a deny list of private names and IDs on your computer, run `git config nami.denylist <file>` (the file format is in `ops/verify_open_source_clean.py`). A hook cannot stop `git push --no-verify`, so the CI runs the same scan on the commits of each PR. |
| Files at the top level | The build and deploy files (`Dockerfile`, `docker-compose.yml`, `deploy.sh`), the project settings, and the documents (`README.md`, `AGENTS.md`, `LICENSE`). |

- If a change needs a new file or folder at the top level, give the reason in the PR. The maintainer decides before the merge.
- Do not commit databases, logs, `.env` files, backups (`*.bak*`) or temporary files.
- Keep the work files of a coding agent (notes, probes, copies of data) out of the repository and out of the deploy root.

### The deploy root

The deploy root is the folder on the production host that has `.env` and `data/`. There are two types:

- A clone: the deploy root is a clone of this repository, and `deploy.sh` gets the published image or builds one there (`docs/HOWTO.md`, "Run her on a server with the code").
- Image only: the image is built in a different location. Then the deploy root has no source code. `ops/` is the only exception, because the cron jobs run from it.

Apart from the files of the repository, the deploy root has only these entries:

| Path | Contents | Written by |
|---|---|---|
| `.env` | The secrets and the settings. The watchdog and the backup job read this file. Mode 600. | The maintainer |
| `ops/` | In an image-only deploy root: a copy of `ops/` from `main`. The cron jobs from `ops/install_watchdog.sh` run `watchdog.sh` (each 2 minutes), `backup_db.sh` (at 04:15 each day) and `error_issues.py` (each 30 minutes: one GitHub issue for each class of production error; one issue with the label `from-nami` for each bug report of her `report_bug` tool; only in the private repository that `ERROR_ISSUES_REPO` of `.env` names) from `ops/`. | The maintainer, after a change to `ops/` |
| `run/` | The lock files and the state file of the watchdog and the backup job; `error_issues.json` (the offset in `errors.log`, the classes that wait, and under `reports` the outcome of each bug report: `posted #<n>` or `refused <reason>`) and `error_issues.log` (one line for each post and each refused report) of the error job. The error job reads her bug reports from `data/bot.db` read-only. | The cron jobs |
| `backups` | The folder where the backup job writes. It can be a link to `data/backups`. | The backup job |
| `000 temp/trashbin/` | The files that the backup and restore programs retired. The backup job deletes a file after 7 days in this folder. | The cron jobs |
| `data/` | The data of the bot. The container sees this folder as `/data`. | The bot |

`data/` has only these entries:

| Path | Contents |
|---|---|
| `bot.db`, `bot.db-wal`, `bot.db-shm` | The database. |
| `backups/` | `pre-deploy-*.db`: the copies from before a deploy; keep the newest 5. `bot-YYYYMMDD-HHMM.db`: the backup job keeps the newest 7, and a maximum of 4 older ones from Sundays. |
| `logs/` | `app.log`, `events.log` and `errors.log`, and their rotated copies (`app.log.1`). With `DEBUG_TOPICS`: `debug.log`, its rotated copies (`debug.log.1`), and `debug.log.start` (the write time of the first line of `debug.log`, mode 600); a rotated copy is deleted when its first line is 7 days old. |
| `diary/` | Her diary files (`DIARY_DIR`). |
| `room/` | `room.json`: the things in her room (`ROOM_DIR`). |
| `world/` | `visits.json`: her history, and the ID of the visit that is open. `terrain.json`: her land and body. `world.json`: read-only source for the first import (`WORLD_DIR`). |
| `android/` | `adbkey` and `adbkey.pub`: the ADB key of the bot for her phone. `adbkey` is mode 600. The container finds it through `ADB_VENDOR_KEYS`. |
| `env_override.json` | The settings that override `.env`. |
| `provider_keys.json` | The API keys of the model providers that the owner set in the control app. Mode 600. A key here wins over the key in `.env`. |
| `heartbeat` | The file that the watchdog reads. |

- In an image-only deploy root, do not keep a copy of the source code. The image has the code.
- Do not make a copy of `.env`. A copy keeps old secrets.
- Do not make `*.bak*` files or folders.
- Put temporary files in a folder from `mktemp -d`. Delete that folder before you complete the task.
- If you find an entry that is not in these tables, tell the maintainer. Do not delete production data without approval from the maintainer.

## Production data

- Do not make a copy of a production database next to `bot.db`. The deploy script makes a copy in `/data/backups` and keeps the newest 5.
- If you must make a copy for a risky manual change, put it in `/data/backups`. Delete it when the change is verified.
- A backup keeps data that `/forgetme` deleted. So keep only the backups that are necessary.
- The backup job moves a retired backup to `000 temp/trashbin/`. After 7 days in that folder, the backup job deletes it.
