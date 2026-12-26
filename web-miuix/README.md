# web-miuix: the control app with miuix

This folder is the control app of Nami written with the [miuix](https://github.com/compose-miuix-ui/miuix) library (Apache-2.0): Kotlin, Compose Multiplatform, the target `wasmJs`. It uses the JSON API of `app/control_api.py`. It is the only control app: the HTML page of `app/web/` was removed.

## How the app starts

- The address of the Mini App is `/`. The server answers it with a redirect to `/m/` and the same query. It answers 503 when the image has no bundle in `app/web/miuix/`.
- `bridge.js` waits 60 seconds for `namiStarted()`. When the Kotlin app has not started by then, or a script error comes first, the loading screen shows the notice `start_failed` of `/texts.json` in the language of the Telegram user.
- `bridge.js` sends one fixed word to `/ui.json?seen=` (`started`, `start_timeout`, `script_error` or `rejection`). The server writes one INFO line for each word, at most one in 60 seconds.

## Design

The pages follow the example app of miuix (https://github.com/compose-miuix-ui/miuix, tag `v0.9.5-rc02`, folders `example/shared` and `example/web`; Copyright 2025, compose-miuix-ui contributors; Apache-2.0). Each file that has code or a pattern from the example names its source in a comment. `LICENSE-Apache-2.0.txt` in this folder is the text of the Apache-2.0 license. `build.sh` and `build.ps1` copy it into the bundle.

- The first page of the tab Settings has rows that open a page, and only the language and the restart as controls. The rows are in cards: her, the models and the cost, the program. Each of these rows has a sign in a square of its color (`IconRow`; the shape is that of KeiHome).
- The page Models has two levels. The first one shows which model answers each use, and the providers. A use opens a page: the first model in one card, the ones that take over when it fails in the next card. The page of the replies also has the settings of the reply model.
- A group of settings can have parts, and a setting can need another one (`part` and `under` in `app/settings_table.py`). A part is a card with a title. A setting that needs another one is under it, farther right, and it is not there while that one is off.
- A row has the name at the left, and the value or the control at the right. A second line holds a fact of the row (a time, a count). It holds no text that tells about the row.
- A row with a note has an (i) button beside its name. A note of 200 characters or less opens as a popup that grows from the button (a Chinese or Japanese character counts 2). A longer note opens as a sheet. The page Models has its note behind the (i) button of the top bar.
- Some states decide if a row can change, or if a change has an effect. Such a state stays on the page as the second line of the row. There are 3 such states. Her own messages are off for the bot or for the chat. The page Models replaces a model setting. The key test of a provider after a change in its sheet tells if its key works.
- A provider of the control app opens a sheet (`Providers.kt`). The sheet that adds a provider has two steps. Step one has a grid of the presets and one row for each request format. Step two has the key, the name and the connect button (a saved provider has the button Save). The format, the base URL and the headers are under "Advanced". The base URL follows the format until the owner edits it. A choice in a sheet is a `WindowSpinnerPreference`: its list is in a window-level dialog, above the sheet. A list in the popup host is drawn under the sheet. The sheet keeps the content of its first composition, so a value that arrives later reaches it through a state (`rememberUpdatedState`). In the content of the sheet, a step is a branch of `if`/`else`. With an early `return@Column` there, the preset grid stayed empty after the presets arrived (the cause was not examined).
- The row "Add a model" on the page of a use opens a sheet with the provider, the model and one button.
- A number opens a dialog with a field (`component/ArrowSection.kt` of the example). The time zone opens the same dialog. Its field starts with the zone of the device when no name is stored. A name that the server refuses stays in the field, with the reason under it. A restart and a change that takes something away ask in a dialog. The button has the error color only for the second: delete a memory, reset a feeling, remove a key or a provider.
- A deeper page comes in from the right, and leaves to the right when the owner goes back. A tab fades. The leaving page is gone before the new one is at its place (`pageMotion` in `Main.kt`). With less motion on the device, each change fades.
- On the page of its group, a setting can have a shorter name (`setshort_<KEY>` in the catalogs). The other places show the full name.
- The big title ends with "…" after two lines (`twoLines` in `Main.kt`): the name of a chat can be long.
- A page scrolls under the top bar, moves its big title, and has the spring of miuix at its two ends (`utils/PageUtils.kt`, `pageScrollModifiers`).
- `loading.js` and the `.wait` styles of `app.css` are the loading screen of `example/web` (`index.html`, `styles.css`): a bar that fills with the downloaded bytes of the wasm. `bridge.js` ends it in `namiStarted()`; the start check of `bridge.js` does not use it.

### Rules of a page

`python ops/check_app_ui.py` checks these rules, and `checks.yml` runs it on each PR. Each rule is one entry of its `RULES`, with the exempt names and their reasons.

- Give each fact its own line, or the right side of its row. Put no "·", "|" or "・" between facts.
- Name the action on a button. Do not use OK, Submit, Confirm, Yes or Done.
- Write no word in capitals, apart from a known acronym.
- Say what a thing does. Do not say what it is not.
- Put no emoji in a text of the app. A key that a Telegram button also uses gets an `app_` key of its own.
- Use one word for one thing in each language (stickers, own messages, cost).
- Keep the name of a setting, a group, a tab or a value at 40 columns or less (a Chinese or Japanese character counts 2).
- Delete a served text or an `app_` key that nothing reads.
- Use no gradient (the light of the lamp in her room is exempt), no border stroke, no badge, no monospace font, no sparkle icon, and no heavier font for the chosen item.

These rules need judgment:

- Delete text first.
- Say one fact one time.
- Put a note behind (i).
- Put a control beside the thing that it changes.
- Give each view one filled button.
- Give each row that opens something the arrow of `ArrowRow`.
- While a page loads, show `Waiting()`: the sign, or what went wrong with a button that asks again. `failure()` gives the words for a status. Show no status number.
- Hide what does not apply: a row with a count of 0, a card with no row.
- Use color only for meaning. The signs on the first page of the tab Settings have a color each, to find a row fast.
- Look at a picture of the page (`tests/eval/app_shots.mjs`), then delete more.

Some rules for web pages do not apply here:

- The fold of a laptop screen: the app runs in Telegram on a phone, and its pages scroll.
- Tabs in the address: Telegram shows no address bar. The app reads `?tab=` and `?page=` only when a link opens it.
- Brand logos: the pages show no other product. The About text names the licenses.
- Charts: the pages have no values over time. A count is a number.
- Skeletons: a page asks one server for a small answer. The sign of `Waiting()` is sufficient.

### The glass layers

The layers above the content are glass. The top bar, the tab bar, a popup, a list of choices, a dialog and a sheet blur the page behind them. The cards of a page are plain miuix cards. The pattern is that of the Android app KeiHome (https://github.com/hosizoraru/KeiHome, commit `49806a1`, Apache-2.0; its `docs/miuix-os4-playbook.md`). The components are those of `miuix-glass` (0.9.5-rc02 when the layers were made; now 0.9.5-rc04). `Glass.kt` names the files of KeiHome that it follows; no file of KeiHome is copied.

- `Main.kt` records the page content one time (`rememberLayerBackdrop`, `layerBackdrop`). The bars and the popup host of the `Scaffold` are outside the recording.
- The cards and the buttons of miuix 0.9.5-rc02 have squircle corners (`miuix-squircle` is a part of `miuix-ui`).
- The blur has a cost on the GPU of the device. `bridge.js` turns it off in 3 cases: the address has `?blur=0`; the device asks for less transparency (`prefers-reduced-transparency`); or the frame check found the blur too slow. Without the blur, each glass layer has its opaque fill.
- The frame check (`namiBlurWatch` in `bridge.js`): while a finger moves on the page, it takes the time between two frames, for 120 frames after each load. The limit is 34 ms (2 frames of a 60 Hz screen). If more than a quarter of the frames take longer, the blur goes off at once. It then stays off on this device for 7 days. `?blur=1` turns it on for one load.

## Build

The `miuix` stage of the `Dockerfile` builds the bundle with `build.sh`, and the production image gets it in `app/web/miuix/`. Gradle needs 3 GB of memory or more (`gradle.properties`). The fonts have a Docker layer of their own, so a change of the Kotlin code does not make them again.

To build on Linux by hand (Java 17 or newer, python3 with venv, curl, unzip):

1. Run `bash web-miuix/build.sh`. The script keeps Gradle 9.9.4, the Gradle cache and the fonts in `.miuix-cache/` at the top of the repository (in `.gitignore`).
2. Copy `web-miuix/build/dist/wasmJs/productionExecutable/` (without `*.map`) to `app/web/miuix/`.

To build on Windows (`build.ps1`):

1. Copy this folder to a job folder on the build machine.
2. In that copy, run `powershell -NoProfile -ExecutionPolicy Bypass -File build.ps1`. The script downloads Gradle 9.9.4 into `..\gradle-dist`, keeps the Gradle cache in `..\gradle-home`, and runs on cores 1 to 8 (affinity mask `1FE`) at low priority. With `-AllCores` it uses all cores at normal priority. The first build took 22 minutes, a later one 1 to 2 minutes; the log is `build.log`.
3. Copy `build\dist\wasmJs\productionExecutable\` (without `*.map`) back to `app/web/miuix/`. A copy with `scp` (SFTP) from a Windows OpenSSH server can stop each file at 204,800 bytes. If it does, make one zip on the build machine and copy it with `scp -O`.

## The font

The canvas of Compose has no font of the device, so the app has its own: MiSans (Xiaomi, https://hyperos.mi.com/font/en). Its license (`MiSans-License.pdf` in the bundle) allows free commercial use and the font in an app, with these conditions: the app says that it uses MiSans (the About text does), the font is not changed, it is not distributed alone, and the license stays with each copy. So:

- `build.ps1` downloads `MiSans.zip` and the license from Xiaomi, checks their SHA-256, and takes `MiSans-Regular.otf` (6.6 MB) as it is; it is not committed (`.gitignore`).
- MiSans covers 10,210 of the 10,486 characters of the four catalogs and of the common Chinese and Japanese characters (measured 2026-11-21). It has no emoji.

## The emoji font

The emoji come from Fluent UI Emoji (Microsoft, MIT, https://github.com/microsoft/fluentui-emoji), Flat style, commit `1ffb34c`. The About text names it, and `FluentUI-Emoji-LICENSE.txt` is in the bundle.

- `emoji/make_font.py` takes the SVG of each emoji and compiles one COLRv1 font with nanoemoji 0.16.0: `nami_emoji.ttf`, 1,029,344 bytes, 1,390 code points (measured 2026-11-21). It needs about 11 minutes with 8 cores, so `build.ps1` makes it once and keeps it in `..\emoji-cache`. It is not committed.
- `Main.kt` preloads it; Compose then uses it for each glyph that MiSans has not.
- The font has 69 of the 73 emoji of the four catalogs. The other 4 are the letters of the flags: Fluent UI Emoji has no flags. Until the font is loaded, `plain()` in `Data.kt` removes each emoji; after, only the letters of the flags.

With no bundle in `app/web/miuix/`, `/` answers 503.

## Versions

The versions of Kotlin and Compose are those of the miuix release v0.9.5-rc06 (its `gradle/libs.versions.toml`). The versions are Kotlin 2.5.0, Compose Multiplatform 1.13.0 and Gradle 9.9.4. The libraries `top.yukonga.miuix.kmp:miuix-ui`, `miuix-icons-symbol`, `miuix-preference` and `miuix-glass` (with `miuix-blur` and `miuix-material`) have the version 0.9.5-rc06. The miuix release is a release candidate.

- Since 0.9.5-rc03 the icons are `MiuixIcons.Symbol.*` of `miuix-icons-symbol`; `miuix-icons` was removed. A symbol is a `VariableSymbol`: `rememberSymbolPainter` gives a painter for `Icon`, and `toImageVector()` gives an `ImageVector` for the tab bar.
- Since 0.9.5-rc04 each module of miuix is a Kotlin Archive for `wasmJs`. The coordinates have no `-wasm-js` suffix, and Gradle chooses the variant. It needs Kotlin 2.5.0.
