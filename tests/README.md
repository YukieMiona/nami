# Tests

This directory holds the test suites, the runner, and the offline guard.

## Files

| File | Function |
|---|---|
| `manifest.py` | Gives the 25 suites in `SUITES`. Each entry gives the script, the timeout, the modules that are necessary for the suite, and if it is a critical suite. |
| `run_all.py` | The runner. It runs each suite in a different process and sandbox, without pytest. |
| `controls.py` | The control runs: it removes one guard at a time and proves that the named assertions fail. |
| `test_suites.py` | A pytest driver for the same suites, with the same rules as the runner. |
| `runner_policy.py` | Rules for the two drivers: how to read suite output, when a suite can skip, and how to make and remove sandboxes. |
| `offline_guard.py` | The offline guard. It stops network access, the `.env` file with your secrets, and production databases. |
| `guard_bootstrap.py`, `sitecustomize.py` | Load the offline guard into each child process. If the guard does not load, the process stops. |
| `conftest.py` | pytest setup: the `--allow-empty` and `--allow-skips` options, `BOT_ROOT`, and the offline guard. |
| `suites/` | The suites. |
| `doubles/` | The test doubles that the suites and the tools of `eval/` share: `replykit.py` (one reply through the real reply path) and `fake_anthropic.py` (a fake `anthropic` SDK). Import them as `tests.doubles.<module>`. |
| `eval/` | The tools for agents (`nami_cli.py`, `app_page.py`), the first page of the README on a clean host (`first_page.py`), the check of the page of the control app (`app_page_check.mjs`), the prompt comparison and the programs that call a real model. |

## Run the tests

Use the runner:

```bash
python tests/run_all.py                      # all suites; a skip is a failure
python tests/run_all.py --allow-skips        # non-critical suites can skip
python tests/run_all.py -k runner_safety     # suites whose name contains the text
python tests/run_all.py -k no_such_suite --allow-empty   # exit 0 if no suite matches
```

Or use pytest:

```bash
python -m pytest tests/test_suites.py -k runner_safety -v
python -m pytest tests/test_suites.py --allow-skips
python -m pytest tests/test_suites.py -k no_such_suite --allow-empty
```

On a machine with a small memory, add `-j 1` to the runner.

The workflow `.github/workflows/ci.yml` runs ruff and all suites for each PR and for `main`.

You can also run one suite directly: `python tests/suites/test_suite_ops.py`. A suite that reads a locale catalog sets `BOT_LOCALE` itself, so a direct run and a run through the runner use the same locale.

## Control runs

A control run removes one guard, to prove that a test catches it. Make a branch `try/<name>` from the branch that has the guard and the test. Do not change the code there. Add only the list `tests/controls.toml`:

```toml
[[control]]
name = "a build has one layer"
suite = "ops/world-body/body/test/session.test.mjs"   # or a name of manifest.py, such as "test_suite_db"
file = "ops/world-body/body/actions.mjs"
old = '''if (![a, b, c].includes(1)) return'''            # must be in the file one time
new = '''if (false) return'''
fails = ["build refuses more than 16 cells, a thick shape and a block that place does not take"]
```

- Use nonempty text for each field, except `new = ""` to delete a guard. In `fails`, list each full name once, including colons but excluding failure details.
- For Python, use the names of `check` calls. For Node, select one `*.test.mjs` file with distinct test names. Include failed parent tests in `fails`.
- Each listed check must run and pass on the unchanged code. Run every baseline check again after the edit. Only a Python suite that stops at its first failed `check` can stop early.
- In place of `file`, `old` and `new`, use `patch` for the text of a `git diff`. To show that a test fails on the code before a change, use the diff that goes back: `git diff HEAD origin/main -- app/`.
- The push starts the workflow `.github/workflows/controls.yml`. To run the list on this computer, use `python tests/controls.py`.
- A second push that does not change the list starts no run. Use `gh workflow run controls.yml --ref try/<name>`.
- The run is green (exit code 0) when each control is `caught`: the suite passes on the unchanged code, and then exactly the assertions of `fails` fail.
- The run is red in these cases, and a line that starts with `RED` gives the control and the reason:
  - nothing fails, or an assertion of `fails` does not fail;
  - another assertion fails;
  - the suite runs no checks, skips a check, crashes or times out, even after a failed assertion;
  - the change does not apply, changes nothing or points outside the copy;
  - the suite does not pass on the unchanged code.
- Delete the branch after you have the result. Do not put a list on `main`.

## The test image

The test image has the packages of `requirements/requirements.txt` and `requirements/requirements-dev.txt`, `ffmpeg`, `adb` and `git`. It has no code: mount the checkout at `/app`. It is the `test` target of the `Dockerfile`:

```bash
docker build --target test -t nami-dev:local .
docker run --rm -v "$PWD:/app" -w /app nami-dev:local python tests/run_all.py -j 1
docker run --rm -v "$PWD:/app" -w /app nami-dev:local python tests/eval/nami_cli.py say "在吗" --answer "在" --json
```

- Build the image again after a change of `requirements/requirements.txt`, `requirements/requirements-dev.txt` or `requirements/requirements-lock.txt`.
- The workflow `.github/workflows/test-image.yml` builds the image and runs one `nami_cli.py say` in it, for each PR that changes the `Dockerfile`, a requirements file or `requirements/requirements-lock.txt`.
- `docker build .` with no target builds the production image (the last stage).

## The conversation bench

`tests/eval/talk_bench.py` puts each case of `tests/eval/talk_cases.json` through the real reply path with the real reply model. Code checks what it can (language, bubbles, tool calls, numbers that must be there, words that must not be there), and a judge model reads the rubric of the case. Run it in the test image, with the model settings of a deploy in the environment:

```bash
python tests/eval/talk_bench.py --runs 2 --judge anthropic:claude-opus-5-5 --votes 3 --out /tmp/bench/main.json
python tests/eval/talk_bench.py --compare /tmp/bench/main.json /tmp/bench/branch.json
python tests/eval/talk_bench.py --dry-run    # fake models: no network, no key, no score
```

- `--judge <provider>:<model>` gives the judge. The providers are `primary`, `fallback`, `anthropic` and each name of `MODEL_PROVIDERS`. With no `--judge`, the judge is the primary model, which favours its own answers when it is also the model under test.
- `--votes N` asks the judge N times. A rubric line passes by majority, so use an odd N.
- The result file keeps the judge and each vote. `--compare` prints the judge of each file and the share of lines with a split vote.
- A photo, the text of a post and the voice engine come from the case or from a fake. The docstring of the program gives the form of a case.

## The page of the control app

`tests/eval/app_page_check.mjs` loads the control app in headless Chrome, with the synthetic data of `tests/eval/app_page.py`. The app is the bundle of `web-miuix/` in `app/web/miuix/`: build it first with `bash web-miuix/build.sh`, and copy `web-miuix/build/dist/wasmJs/productionExecutable/` to `app/web/miuix/`. The check uses the size of a phone (400 x 860) and touch input. It needs Node 22 or newer, Chrome and the packages of `requirements/requirements.txt`. It uses no npm package.

```bash
node tests/eval/app_page_check.mjs                      # starts app_page.py serve on port 18788
node tests/eval/app_page_check.mjs --url "<address>"    # uses a server that runs already
```

- The check fails (exit 1) in these cases:
  - a script of the page throws or logs an error;
  - a request gets a status of 400 or more;
  - `/` does not go to `/m/`, or the app does not start within 60 seconds;
  - a touch drag does not move the settings tab or the group page "conversation", or the page has no end after 30 drags;
  - the first number field does not ask for the number keyboard (`inputmode` is not `numeric` or `decimal`);
  - the typed text `x2048` and the Done key do not send `{"value":2048}`;
  - the page does not turn off the vertical swipes of Telegram.
- The last line is `PAGE CHECK passed` or `PAGE CHECK failed`. Each problem has a `problem:` line before it.
- Chrome gets a double of the Telegram script, so the check uses no network.
- Set `CHROME` and `PYTHON` if the programs have other names than `google-chrome` and `python3`.
- The workflow `.github/workflows/app-page.yml` builds the bundle and runs the check for each PR that changes `web-miuix/`, the control API, the locales or the check. The first build takes about 11 minutes more for the emoji font; the workflow keeps the fonts and Gradle in a cache.

## Pass and fail rules

### Critical suites

- 19 of the 25 suites have `critical=True`.
- A critical suite cannot skip. If a critical suite skips or does not find a dependency, the result is a failure, also with `--allow-skips`.
- `--allow-skips` applies to non-critical suites only.
- If a suite file in the manifest is missing, the result is a failure. The runner does not skip a suite without a message.

### If no suite has the name

If no suite name contains the `-k` text, `run_all.py` exits with code 2 and pytest exits with code 5. Add `--allow-empty` to exit with code 0.

### Output markers

The runner reads the output of each suite, not only its exit code.

- Tokens such as `FAIL`, `FAILED1`, `ERROR 1` and `Errors 2` make the suite fail.
- `Traceback`, an unhandled `AssertionError`, `0 asserts` and `collected 0 tests` also make the suite fail.
- These words do not cause a failure: `FAILOVER`, `FAIL_SAFE`, `zero errors`, `0 errors`, `no errors`, and `expect Error when …`. These words do not hide a `FAIL 1` marker on the same line.

If a test gets a result that you know will occur, do not print "failed". Print "unavailable" or an equivalent word.

## The offline guard

The offline guard uses Python audit hooks. It applies to the test process and to each child process.

It stops these operations:

- outgoing TCP and UDP connections, DNS lookups, and loopback connections that are not on the allow list;
- access to the `.env` file in the code root (you can use `.env.example`);
- access to `bot.db`, `bot.sqlite`, `bot.sqlite3` and their `-wal`, `-shm` and `-journal` files in the code root, also through SQLite URIs and symbolic links;
- the use of Python flags that remove audit hooks (`-S`, `-I`, `-E`, and flags that contain these letters together, such as `-BS`). `GuardedPopen` raises `PermissionError` for these flags. The flag scan stops at `--`, `-`, `-c`, `-m` or a script name. Thus the offline guard does not stop a process because of text in a code string or a script argument. You can use `-s`.

It does not stop these operations:

- the use of the asyncio self-pipe on Windows, and of AF_UNIX sockets in temporary sandboxes;
- the start of native programs such as `git` and `sh`. These programs have no Python audit hooks, so the offline guard does not control them.

If the offline guard does not load in a child process, the process stops with exit code 1. `sitecustomize.py` and `guard_bootstrap.py` write the error to stderr.

## Environment and dependencies

- The runner removes secrets from the environment of each suite. It removes `PRIVATE_KEY`, `LLM_API_KEY`, `LLM_FALLBACK_API_KEY`, `TG_BOT_TOKEN`, `SOCKS_PROXY`, `OWNER_IDS`.
- It also removes each variable with a name that contains `TOKEN`, `KEY`, `SECRET`, `PASSWORD` or `PROXY`.
- It sets synthetic values for these variables. It does not read the values from the host.
- It keeps the system variables that are necessary for processes: `PATH`, `SYSTEMROOT`, `WINDIR`, `TEMP` and `TMP`.
- It does not set `BOT_LOCALE`. Each suite that needs a locale sets it.
- `offline_guard.collect_dependency_paths` gives the parent `sys.path` and the paths of imported packages to child processes. Thus a child that starts with `env={}` can import its dependencies.

## Timeouts and sandboxes

- Each suite has a timeout. If a suite runs longer, the runner stops its process tree and records the timeout.
- Each run gets an ID of 32 hexadecimal characters, so two runs at the same time do not use the same sandbox.
- The runner does not make sandboxes in the code root. To select the location, set `TEST_TMPDIR` or `BOT_TEST_TMP_ROOT`. The location must be a sandbox root that the runner made before.
