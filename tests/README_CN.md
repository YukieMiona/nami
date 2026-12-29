# 测试

本目录包含测试套件、测试运行器和离线守卫。

## 文件

| 文件 | 作用 |
|---|---|
| `manifest.py` | 在 `SUITES` 中登记 25 个套件。每一项写明脚本、超时时间、套件需要的模块，以及是否为关键套件。 |
| `run_all.py` | 测试运行器。每个套件在自己的进程和沙盒里运行，不依赖 pytest。 |
| `controls.py` | 对照运行：每次去掉一个保护，证明指定的断言会失败。 |
| `test_suites.py` | 运行同一批套件的 pytest 驱动，规则和运行器相同。 |
| `runner_policy.py` | 两个驱动共用的规则：怎样读取套件输出、什么时候允许跳过、怎样创建和删除沙盒。 |
| `offline_guard.py` | 离线守卫。它阻止网络访问、真实的 `.env` 文件和生产数据库。 |
| `guard_bootstrap.py`、`sitecustomize.py` | 把离线守卫加载到每个子进程。守卫加载失败时，进程直接退出。 |
| `conftest.py` | pytest 设置：`--allow-empty` 和 `--allow-skips` 选项、`BOT_ROOT`，以及离线守卫。 |
| `suites/` | 各个套件。 |
| `doubles/` | 套件和 `eval/` 工具共用的测试替身：`replykit.py`（走一次真实回复路径）和 `fake_anthropic.py`（假的 `anthropic` SDK）。用 `tests.doubles.<模块>` 导入。 |
| `eval/` | 给代理用的工具（`nami_cli.py`、`app_page.py`）、控制应用页面的检查（`app_page_check.mjs`）、提示词对比，以及调用真实模型的程序。 |

## 运行测试

用运行器：

```bash
python tests/run_all.py                      # 全部套件；跳过算失败
python tests/run_all.py --allow-skips        # 非关键套件可以跳过
python tests/run_all.py -k runner_safety     # 名字包含这段文字的套件
python tests/run_all.py -k no_such_suite --allow-empty   # 没有匹配的套件时以 0 退出
```

或用 pytest：

```bash
python -m pytest tests/test_suites.py -k runner_safety -v
python -m pytest tests/test_suites.py --allow-skips
python -m pytest tests/test_suites.py -k no_such_suite --allow-empty
```

内存小的机器上，给运行器加上 `-j 1`。

每个 PR 和 `main` 都由工作流 `.github/workflows/ci.yml` 运行 ruff 和全部套件。

也可以直接运行一个套件：`python tests/suites/test_suite_ops.py`。读取语言目录的套件自己设置 `BOT_LOCALE`，所以直接运行和通过运行器运行使用同一个语言。

## 对照运行

对照运行去掉一个保护，用来证明有测试能发现它。从包含该保护和测试的分支建立分支 `try/<名称>`。不要在这个分支上修改代码，只添加清单 `tests/controls.toml`：

```toml
[[control]]
name = "a build has one layer"
suite = "ops/world-body/body/test/session.test.mjs"   # 或 manifest.py 里的名字，例如 "test_suite_db"
file = "ops/world-body/body/actions.mjs"
old = '''if (![a, b, c].includes(1)) return'''            # 在文件里必须只出现一次
new = '''if (false) return'''
fails = ["build refuses more than 16 cells, a thick shape and a block that place does not take"]
```

- 如果要删除保护条件，填写 `new = ""`。其余字段都要填写非空文本。`fails` 列出完整名称，保留名称中的冒号，不写失败详情。每个名称只写一次。
- Python 测试使用 `check` 的检查名称。Node 测试选择一个 `*.test.mjs` 文件。文件中的测试名称不能重复。`fails` 也要列出失败的父测试。
- 在未改动的代码上，清单中的每项检查都必须运行并通过。改动后必须重跑基线中的每项检查。只有在首次 `check` 失败时按设计停止的 Python 测试集例外。
- 可以用 `patch`（`git diff` 的文本）代替 `file`、`old` 和 `new`。要证明测试在改动前的代码上失败，使用退回的差异：`git diff HEAD origin/main -- app/`。
- 推送会启动工作流 `.github/workflows/controls.yml`。要在本机运行清单，使用 `python tests/controls.py`。
- 如果再次推送时没有修改清单，工作流不会启动。这时使用 `gh workflow run controls.yml --ref try/<名称>`。
- 每个对照都是 `caught` 时，运行为绿色（退出码 0）：套件在未改动的代码上通过，然后失败的断言和 `fails` 完全一致。
- 出现以下情况时，运行为红色。以 `RED` 开头的行写明是哪个对照和原因：
  - 没有断言失败，或 `fails` 里的某个断言没有失败；
  - 其他断言失败；
  - 测试集未运行检查、跳过检查、崩溃或超时，即使此前已有检查失败；
  - 改动无法应用、没有改变文件内容，或指向副本外的文件；
  - 套件在未改动的代码上不通过。
- 得到结果后删除该分支。不要把清单放到 `main`。

## 测试镜像

测试镜像包含 `requirements/requirements.txt` 和 `requirements/requirements-dev.txt` 的包，以及 `ffmpeg`、`adb` 和 `git`。镜像里没有代码，运行时把检出目录挂载到 `/app`。它是 `Dockerfile` 的 `test` 目标：

```bash
docker build --target test -t nami-dev:local .
docker run --rm -v "$PWD:/app" -w /app nami-dev:local python tests/run_all.py -j 1
docker run --rm -v "$PWD:/app" -w /app nami-dev:local python tests/eval/nami_cli.py say "在吗" --answer "在" --json
```

- 修改 `requirements/requirements.txt`、`requirements/requirements-dev.txt` 或 `requirements/requirements-lock.txt` 后，必须重新构建镜像。
- PR 修改 `Dockerfile`、依赖文件或 `requirements/requirements-lock.txt` 时，工作流 `.github/workflows/test-image.yml` 构建这个镜像，并在镜像里运行一次 `nami_cli.py say`。
- 不指定目标的 `docker build .` 构建生产镜像（最后一个阶段）。

## 对话测评

`tests/eval/talk_bench.py` 让 `tests/eval/talk_cases.json` 的每个用例走一遍真实的回复流程，使用真实的回复模型。代码检查能判定的项目：语言、气泡数、工具调用、必须出现的数字、不能出现的词。评分模型阅读用例的评分项。在测试镜像里运行，环境中提供部署的模型设置：

```bash
python tests/eval/talk_bench.py --runs 2 --judge anthropic:claude-opus-5-5 --votes 3 --out /tmp/bench/main.json
python tests/eval/talk_bench.py --compare /tmp/bench/main.json /tmp/bench/branch.json
python tests/eval/talk_bench.py --dry-run    # 假模型：不联网，不需要密钥，分数无意义
```

- `--judge <provider>:<model>` 指定评分模型。可用的提供方是 `primary`、`fallback`、`anthropic` 和 `MODEL_PROVIDERS` 中的每个名称。没有 `--judge` 时，评分模型是主模型。主模型同时是被测模型时，它偏向自己的回答。
- `--votes N` 让评分模型回答 N 次。评分项按多数通过，所以 N 使用奇数。
- 结果文件保存评分模型和每一票。`--compare` 输出每个文件的评分模型，以及投票不一致的评分项比例。
- 照片、帖子正文和语音引擎来自用例或替身。用例的格式见程序开头的说明。

## 控制应用的页面

`tests/eval/app_page_check.mjs` 在无头 Chrome 里加载控制应用，数据是 `tests/eval/app_page.py` 的合成数据。控制应用是 `web-miuix/` 在 `app/web/miuix/` 中的构建包：先用 `bash web-miuix/build.sh` 构建，再把 `web-miuix/build/dist/wasmJs/productionExecutable/` 复制到 `app/web/miuix/`。检查使用手机尺寸（400 x 860）和触摸输入。它需要 Node 22 或更新版本、Chrome 和 `requirements/requirements.txt` 的包。它不使用 npm 包。

```bash
node tests/eval/app_page_check.mjs                      # 在端口 18788 启动 app_page.py serve
node tests/eval/app_page_check.mjs --url "<address>"    # 使用已经运行的服务器
```

- 以下情况检查失败（退出码 1）：
  - 页面脚本抛出异常或记录错误；
  - 请求得到 400 或更高的状态；
  - `/` 没有转到 `/m/`，或者应用在 60 秒内没有启动；
  - 触摸拖动不能移动设置标签页或分组页面 "conversation"，或者拖动 30 次后页面没有到底；
  - 第一个数字输入框不请求数字键盘（`inputmode` 不是 `numeric` 或 `decimal`）；
  - 输入文字 `x2048` 后按完成键，不发送 `{"value":2048}`；
  - 页面不关闭 Telegram 的垂直滑动。
- 最后一行是 `PAGE CHECK passed` 或 `PAGE CHECK failed`。每个问题之前有一行 `problem:`。
- Chrome 得到 Telegram 脚本的替身，所以检查不使用网络。
- 如果程序名不是 `google-chrome` 和 `python3`，设置 `CHROME` 和 `PYTHON`。
- 工作流 `.github/workflows/app-page.yml` 对每个修改 `web-miuix/`、控制 API、语言目录或这个检查的 PR 构建构建包并运行检查。第一次构建因为表情字体多用约 11 分钟；工作流把字体和 Gradle 保存在缓存中。

## 运行器怎样判断通过或失败

### 关键套件

- 25 个套件中有 19 个设置了 `critical=True`。
- 关键套件不能跳过。关键套件跳过或缺少依赖时，结果就是失败，即使加了 `--allow-skips` 也一样。
- `--allow-skips` 只对非关键套件生效。
- 如果清单里的某个套件文件不存在，结果是失败。运行器不会悄悄少跑套件。

### 没有匹配的套件

如果 `-k` 没有匹配到任何套件，`run_all.py` 以退出码 2 退出，pytest 以退出码 5 退出。加上 `--allow-empty` 后以 0 退出。

### 输出标记

运行器会读取每个套件的输出，而不只看退出码。

- `FAIL`、`FAILED1`、`ERROR 1`、`Errors 2` 这类标记会让套件失败。
- `Traceback`、未处理的 `AssertionError`、`0 asserts` 和 `collected 0 tests` 也会让套件失败。
- 有些词不算失败：`FAILOVER`、`FAIL_SAFE`、`zero errors`、`0 errors`、`no errors`，以及 `expect Error when …`。这些词不会掩盖同一行里真正的 `FAIL 1`。

测试里遇到预期中的结果时，不要打印 "failed"，改写 "unavailable" 之类的词。

## 离线守卫

离线守卫使用 Python 审计钩子，作用于测试进程和每个子进程。

它会阻止：

- 对外的 TCP 和 UDP 连接、DNS 查询，以及不在允许列表里的回环连接；
- 代码根目录下真实的 `.env` 文件（允许 `.env.example`）；
- 代码根目录下的 `bot.db`、`bot.sqlite`、`bot.sqlite3` 及其 `-wal`、`-shm`、`-journal` 文件，经由 SQLite URI 或符号链接访问也会被阻止；
- 会去掉审计钩子的 Python 参数（`-S`、`-I`、`-E`，以及 `-BS` 这类组合形式）。遇到这些参数时，`GuardedPopen` 会抛出 `PermissionError`。参数扫描在遇到 `--`、`-`、`-c`、`-m` 或脚本名时停止，所以代码字符串或脚本参数里的文字不会触发阻止。`-s` 是允许的。

它允许：

- Windows 上 asyncio 的 self-pipe，以及临时沙盒里的 AF_UNIX 套接字；
- `git`、`sh` 这类原生程序。它们没有 Python 审计钩子，所以离线守卫管不到它们。

如果离线守卫没能在子进程里加载，`sitecustomize.py` 和 `guard_bootstrap.py` 会把错误写到 stderr，并以退出码 1 结束进程。

## 环境和依赖

- 运行器会从每个套件的环境里删除密钥。删除的变量包括：`PRIVATE_KEY`、`LLM_API_KEY`、`LLM_FALLBACK_API_KEY`、`TG_BOT_TOKEN`、`SOCKS_PROXY`、`OWNER_IDS`，以及名字里含有 `TOKEN`、`KEY`、`SECRET`、`PASSWORD` 或 `PROXY` 的每个变量。
- 它会填入假的值，不读取主机上的真实值。
- 它保留进程需要的系统变量：`PATH`、`SYSTEMROOT`、`WINDIR`、`TEMP` 和 `TMP`。
- 它不设置 `BOT_LOCALE`。需要语言的套件自己设置。
- `offline_guard.collect_dependency_paths` 会把父进程的 `sys.path` 和已加载包的路径传给子进程，所以用 `env={}` 启动的子进程也能导入依赖。

## 超时和沙盒

- 每个套件都有超时时间。超时后，运行器会结束它的整个进程树并记录这次超时。
- 每次运行都有一个 32 位十六进制的 ID，所以同时运行的两次测试不会共用一个沙盒。
- 沙盒不会建在代码根目录里。用 `TEST_TMPDIR` 或 `BOT_TEST_TMP_ROOT` 指定位置；这个位置必须是运行器拥有的、已经存在的沙盒根目录。
