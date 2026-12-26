// The model providers of the page Models: one row for each provider, and a sheet that adds, changes
// or removes a provider of the control app. The data is `providers` of GET /api/models and
// GET /api/models/presets. A change is POST /api/models/provider/<name> {format, base_url, headers, key}; a
// removal is DELETE /api/models/provider/<name>. A provider of the environment (MODEL_PROVIDERS) or of the old
// settings has a sheet for its key only (POST and DELETE /api/models/key/<name>); its facts are behind its (i) button.
//
// The sheet that adds a provider has two steps. Step one: a grid of the presets, and one row for each
// request format. Step two: the key, the name and the connect button; the format, the base URL and the
// headers are under "Advanced". The sheet of a provider of the control app opens at step two.
//
// The sheet is a GlassBottomSheet with a button in its header (the miuix example,
// https://github.com/compose-miuix-ui/miuix, tag v0.9.5-rc02, example/shared/.../component/GlassBottomSheetDemo.kt;
// Copyright 2026, compose-miuix-ui contributors, Apache-2.0). The format is a WindowSpinnerPreference of
// miuix-preference 0.9.5-rc04: its list is in a window-level dialog (WindowListPopup, WindowComponentHost),
// so it shows above the sheet. A list in the popup host of the Scaffold is drawn under the sheet.
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.rotate
import androidx.compose.ui.text.TextRange
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.input.TextFieldValue
import androidx.compose.ui.text.input.VisualTransformation
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.DpSize
import androidx.compose.ui.unit.dp
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import top.yukonga.miuix.kmp.basic.BasicComponent
import top.yukonga.miuix.kmp.basic.ButtonDefaults
import top.yukonga.miuix.kmp.basic.DropdownItem
import top.yukonga.miuix.kmp.basic.Icon
import top.yukonga.miuix.kmp.basic.Text
import top.yukonga.miuix.kmp.basic.TextButton
import top.yukonga.miuix.kmp.basic.TextField
import top.yukonga.miuix.kmp.glass.GlassBottomSheet
import top.yukonga.miuix.kmp.glass.GlassCard
import top.yukonga.miuix.kmp.glass.GlassIconButton
import top.yukonga.miuix.kmp.icon.MiuixIcons
import top.yukonga.miuix.kmp.icon.symbol.Add
import top.yukonga.miuix.kmp.icon.symbol.Back
import top.yukonga.miuix.kmp.icon.symbol.ChevronForward
import top.yukonga.miuix.kmp.icon.symbol.Close1
import top.yukonga.miuix.kmp.icon.symbol.Link
import top.yukonga.miuix.kmp.icon.symbol.Lock
import top.yukonga.miuix.kmp.preference.WindowSpinnerPreference
import top.yukonga.miuix.kmp.symbol.rememberSymbolPainter
import top.yukonga.miuix.kmp.theme.MiuixTheme
import top.yukonga.miuix.kmp.utils.PressFeedbackType

/** The 4 request formats of a provider (`model_settings.FORMATS`), in the order of the rows of step one. */
private val FORMATS = listOf("openai-chat", "openai-responses", "anthropic-messages", "gemini-generate")

/** The base URL of each format for a provider with no preset: the endpoint of the vendor of the format. The
 * owner changes it for her own endpoint; for such a provider the field is over the connect button. */
private val CUSTOM_ENDPOINTS = mapOf(
    "openai-chat" to "https://api.openai.com/v1",
    "openai-responses" to "https://api.openai.com/v1",
    "anthropic-messages" to "https://api.anthropic.com",
    "gemini-generate" to "https://generativelanguage.googleapis.com/v1beta",
)

/** The most headers of one provider (`model_settings`). */
private const val HEADERS_MAX = 8

/** The host of a base URL (lower case, no port), as the server binds a key to it. A provider of the Messages
 * format with no base URL has the host of Anthropic. */
fun hostOf(baseUrl: String, format: String): String {
    if (baseUrl.isBlank()) return if (format == "anthropic-messages") "api.anthropic.com" else ""
    return baseUrl.trim().substringAfter("://").substringBefore('/').substringBefore('?').substringAfterLast('@').substringBefore(':').lowercase()
}

/** The label of a key field: the word for "key", with the last characters of a stored key after a mask. */
private fun keyLabel(texts: Texts, stored: Boolean, end: String): String = if (stored) texts["models_key"] + " ····" + end else texts["models_key"]

/** The short word of the key test of a change (`test` of the answer), or "" when no test ran. */
private fun testWord(texts: Texts, test: String): String = when {
    test.isEmpty() || test == "not_tested" -> ""
    test == "ok" -> texts["models_test_ok"]
    test == "http_401" || test == "http_403" || test == "no_key" -> texts["models_test_key"]
    test == "timeout" -> texts["models_test_timeout"]
    test == "transport" -> texts["models_test_transport"]
    else -> texts.fill("models_test_failed", "code" to test.removePrefix("http_"))
}

/** The name of a format in the app (a row of step one, an entry of the format list). */
private fun formatName(texts: Texts, format: String): String = texts["models_type_" + format.replace('-', '_')]

/** `text` with only the characters of a provider name (lower case a-z, 0-9, _ and -), at most 32. */
private fun nameText(text: String): String =
    text.lowercase().filter { it in 'a'..'z' || it in '0'..'9' || it == '_' || it == '-' }.take(32)

/** The name that a new provider gets when the owner types none: the id of the preset, else the main part of
 * the host ("api.example.com": "example"), else "custom". A name that a provider has gets "-2", "-3". */
private fun defaultName(preset: JsonElement?, baseUrl: String, format: String, taken: Set<String>): String {
    val host = hostOf(baseUrl, format).split('.').filter { it.isNotEmpty() }
    val base = nameText(preset?.text("id") ?: host.getOrNull(host.size - 2) ?: "").ifEmpty { "custom" }
        .let { if (it.first() in 'a'..'z') it else "p$it" }.take(28)
    if (base !in taken) return base
    return (2..99).map { "$base-$it" }.first { it !in taken }
}

/** The base URL of each format of a preset (`endpoints` of GET /api/models/presets), the default pair
 * first; a preset with no `endpoints` has only its default pair. No preset: the formats of the vendors. */
private fun endpointsOf(preset: JsonElement?): Map<String, String> {
    if (preset == null) return CUSTOM_ENDPOINTS
    val given = preset.obj("endpoints")?.mapNotNull { (format, url) -> (url as? JsonPrimitive)?.content?.let { format to it } }?.toMap()
    return given?.takeIf { it.isNotEmpty() } ?: mapOf(preset.text("format") to preset.text("base_url"))
}

/** One header line of the sheet. */
private data class HeaderLine(val name: String, val value: String)

/** The provider that the sheet shows: null for a new one. */
private class SheetState(val provider: JsonElement?)

/** The result of the key test of the last change of each provider. It stays while the app is open: the page of a use
 * takes the place of this card. */
private var tests by mutableStateOf(mapOf<String, String>())

/** A link can open a sheet: ?page=models&provider=new (the sheet that adds one) or &provider=<name>, once after the
 * first load. */
private var linked = namiQuery("provider")

@Composable
internal fun ProvidersCard(page: ModelsFrame) {
    val texts = page.texts
    val providers = page.data.list("providers")
    var presets by remember { mutableStateOf<List<JsonElement>>(emptyList()) }
    LaunchedEffect(Unit) {
        call("GET", "/api/models/presets") { answer -> if (answer.status == 200) presets = answer.body.list("presets") }
    }
    var sheet by remember { mutableStateOf<SheetState?>(null) }
    var shown by remember { mutableStateOf(false) }
    LaunchedEffect(providers) {
        if (linked.isEmpty() || providers.isEmpty()) return@LaunchedEffect
        val item = providers.firstOrNull { it.text("name") == linked }
        if (linked == "new" || item != null) {
            sheet = SheetState(item)
            shown = true
        }
        linked = ""
    }
    NotedTitle(texts["models_providers"], texts["models_providers_note"])
    PageCard {
        for (item in providers) {
            val name = item.text("name")
            val host = hostOf(item.text("base_url"), item.text("format"))
            val end: @Composable androidx.compose.foundation.layout.RowScope.() -> Unit = {
                Row(Modifier.align(Alignment.CenterVertically), verticalAlignment = Alignment.CenterVertically) {
                    if (item.flag("key_set")) {
                        Icon(painter = rememberSymbolPainter(MiuixIcons.Symbol.Lock), contentDescription = null, modifier = Modifier.size(14.dp), tint = MiuixTheme.colorScheme.onSurfaceVariantActions)
                        Spacer(Modifier.width(4.dp))
                    }
                    if (host.isNotEmpty()) Value(host)
                }
            }
            val note = if (item.text("source") == "app") null else facts(texts, item)
            ArrowRow(title = page.label(name), note = note, state = testWord(texts, tests[name] ?: ""), actions = end) {
                sheet = SheetState(item)
                shown = true
            }
        }
        ArrowRow(title = texts["models_provider_add"]) {
            sheet = SheetState(null)
            shown = true
        }
    }
    val open = sheet ?: return
    if (open.provider != null && open.provider.text("source") != "app") {
        key(open) { KeySheet(page, shown, open.provider, onClose = { shown = false }, onSaved = { name, test -> tests = tests + (name to test) }) }
        return
    }
    // A new sheet for each tap: the fields of an earlier sheet do not stay.
    key(open) { ProviderSheet(
        page = page, show = shown, provider = open.provider, presets = presets,
        taken = providers.map { it.text("name") }.toSet(),
        onClose = { shown = false },
        onSaved = { name, test -> tests = tests + (name to test) },
        onRemoved = { name ->
            tests = tests - name
            shown = false
        },
    ) }
}

/** The note of a provider that the control app did not add: its format, base URL, model and the variable of its key. */
private fun facts(texts: Texts, item: JsonElement): String {
    val key = when (item.text("key_source")) {
        "stored" -> texts.fill("models_key_here", "end" to item.text("key_end"))
        "environment" -> texts.fill("models_key_set", "env" to item.text("key_env"))
        else -> texts.fill("models_key_missing", "env" to item.text("key_env"))
    }
    return listOf(item.text("format"), item.text("base_url"), item.text("model"), key).filter { it.isNotEmpty() }.joinToString("\n")
}

/** The sheet of a provider that the control app did not add: only its key can change. A key that is stored here is
 * used in place of the key of the environment, until the owner removes it. */
@Composable
private fun KeySheet(page: ModelsFrame, show: Boolean, provider: JsonElement, onClose: () -> Unit, onSaved: (String, String) -> Unit) {
    val texts = page.texts
    val name = provider.text("name")
    var key by remember { mutableStateOf("") }
    // `key_set`, `key_source` and `key_end` of now: of the page, then of the last answer.
    var now by remember { mutableStateOf<JsonElement?>(provider) }
    var problem by remember { mutableStateOf("") }
    var test by remember { mutableStateOf("") }
    var busy by remember { mutableStateOf(false) }
    var asking by remember { mutableStateOf(false) }
    fun send(method: String, body: String? = null) {
        busy = true
        problem = ""
        test = ""
        call(method, "/api/models/key/$name", body) { answer ->
            busy = false
            when (answer.status) {
                200 -> {
                    key = ""
                    now = answer.body
                    test = answer.body.text("test")
                    page.reload()
                    page.frame.tell(texts["changed"])
                    onSaved(name, test)
                }
                400, 422 -> problem = answer.body.text("problem").ifEmpty { texts["models_refused"] }
                else -> problem = failure(answer.status)
            }
        }
    }
    GlassBottomSheet(
        onDismissRequest = onClose, show = show, backdrop = LocalBackdrop.current, title = page.label(name), insideMargin = DpSize(12.dp, 0.dp),
        startAction = {
            GlassIconButton(onClick = onClose, modifier = Modifier.padding(start = 12.dp)) {
                Icon(painter = rememberSymbolPainter(MiuixIcons.Symbol.Close1), contentDescription = texts["back"], tint = MiuixTheme.colorScheme.onSurface)
            }
        },
    ) { padding ->
        Column(Modifier.fillMaxWidth().padding(padding).padding(bottom = 24.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
            if (problem.isNotEmpty()) {
                Text(problem, color = MiuixTheme.colorScheme.error, fontSize = MiuixTheme.textStyles.body2.fontSize, modifier = Modifier.padding(horizontal = 16.dp))
            }
            GlassCard(Modifier.fillMaxWidth()) {
                SheetField(key, label = keyLabel(texts, now.flag("key_set"), now.text("key_end")), keyboard = KeyboardType.Password, secret = true) {
                    key = it.take(512)
                    problem = ""
                    test = ""
                }
            }
            TextButton(
                text = texts["save"], enabled = !busy && key.isNotEmpty(),
                onClick = { send("POST", buildJsonObject { put("key", key) }.toString()) },
                colors = ButtonDefaults.textButtonColorsPrimary(), modifier = Modifier.fillMaxWidth().padding(horizontal = 12.dp),
            )
            val word = testWord(texts, test)
            if (word.isNotEmpty()) {
                Text(
                    word, textAlign = TextAlign.Center, fontSize = MiuixTheme.textStyles.body2.fontSize,
                    color = if (test == "ok") MiuixTheme.colorScheme.primary else MiuixTheme.colorScheme.error,
                    modifier = Modifier.fillMaxWidth().padding(horizontal = 16.dp),
                )
            }
            // Only with a key in the environment: with none, a removal leaves the provider with no key.
            if (now.text("key_source") == "stored" && provider.flag("key_env_set")) {
                GlassCard(Modifier.fillMaxWidth()) {
                    TextButton(text = texts["models_key_remove"], enabled = !busy, onClick = { asking = true }, modifier = Modifier.fillMaxWidth().padding(12.dp))
                }
            }
        }
    }
    PageDialog(show = asking, title = texts.fill("models_key_remove_ask", "env" to provider.text("key_env")), onDismiss = { asking = false }) {
        DialogButtons(
            texts["back"], texts["models_remove"], risk = true, onBack = { asking = false },
            onDone = {
                asking = false
                send("DELETE")
            },
        )
    }
}

/** The sheet of one provider of the control app (`provider` null: a new one). */
@Composable
private fun ProviderSheet(
    page: ModelsFrame,
    show: Boolean,
    provider: JsonElement?,
    presets: List<JsonElement>,
    taken: Set<String>,
    onClose: () -> Unit,
    onSaved: (String, String) -> Unit,
    onRemoved: (String) -> Unit,
) {
    val texts = page.texts
    // The sheet keeps the content lambda of its first composition (it is drawn in the popup host), so each value
    // that can change after it is read through a state: the presets arrive after the sheet can open.
    val presetList by rememberUpdatedState(presets)
    val takenNames by rememberUpdatedState(taken)
    // The name of the provider that the sheet changes: that of `provider`, or of a new one after its first save.
    var saved by remember(provider) { mutableStateOf(provider.text("name")) }
    val adding = saved.isEmpty()
    // False: step one (a preset or a format), only for a new provider.
    var chosen by remember(provider) { mutableStateOf(provider != null) }
    // The preset of a new provider; null: a format with no preset.
    var preset by remember(provider) { mutableStateOf<JsonElement?>(null) }
    var format by remember(provider) { mutableStateOf(provider.text("format").ifEmpty { FORMATS[0] }) }
    var baseUrl by remember(provider) { mutableStateOf(provider.text("base_url")) }
    // The base URL follows the format until the owner edits it in this sheet.
    var urlEdited by remember(provider) { mutableStateOf(false) }
    // The name follows the preset (or the host) until the owner types her own.
    var name by remember(provider) { mutableStateOf("") }
    var nameTyped by remember(provider) { mutableStateOf(false) }
    var key by remember(provider) { mutableStateOf("") }
    // The last characters of the stored key ("": no key is stored), from the provider or from the last save.
    var keyEnd by remember(provider) { mutableStateOf(if (provider.flag("key_set")) provider.text("key_end") else "") }
    var keyStored by remember(provider) { mutableStateOf(provider.flag("key_set")) }
    val headers = remember(provider) {
        mutableStateListOf<HeaderLine>().apply {
            (provider.obj("headers") ?: JsonObject(emptyMap())).forEach { (header, value) -> add(HeaderLine(header, (value as? JsonPrimitive)?.content ?: "")) }
        }
    }
    var advanced by remember(provider) { mutableStateOf(false) }
    var problem by remember(provider) { mutableStateOf("") }
    // The result of the last save: the word of the key test, or the number of models of the provider.
    var result by remember(provider) { mutableStateOf("") }
    var good by remember(provider) { mutableStateOf(false) }
    var busy by remember(provider) { mutableStateOf(false) }
    var asking by remember(provider) { mutableStateOf(false) }

    // The preset with the host of the base URL: for a provider of the control app, its endpoints and its key page.
    fun samePreset(): JsonElement? =
        presetList.firstOrNull { item -> endpointsOf(item).any { (f, url) -> hostOf(url, f) == hostOf(baseUrl, format) } }
    fun endpoints(): Map<String, String> =
        if (adding) endpointsOf(preset) else samePreset()?.let { endpointsOf(it) }?.takeIf { format in it } ?: CUSTOM_ENDPOINTS
    fun shownName(): String = if (nameTyped) name else defaultName(preset, baseUrl, format, takenNames)
    fun changed() {
        result = ""
        problem = ""
    }
    fun choose(item: JsonElement?, itemFormat: String) {
        preset = item
        format = itemFormat
        baseUrl = endpointsOf(item)[itemFormat] ?: ""
        urlEdited = false
        headers.clear()
        (item?.obj("headers") ?: JsonObject(emptyMap())).forEach { (header, value) -> headers.add(HeaderLine(header, (value as? JsonPrimitive)?.content ?: "")) }
        changed()
        chosen = true
    }
    fun chooseFormat(next: String) {
        val all = endpoints()
        // The base URL follows the format until the owner edits it. A provider of before keeps a base URL that is
        // not an endpoint of the format of now.
        val follows = !urlEdited && (adding || all[format] == baseUrl)
        all[next]?.let { url -> if (follows) baseUrl = url }
        format = next
        changed()
    }
    val save = {
        busy = true
        changed()
        val body = buildJsonObject {
            put("format", format)
            put("base_url", baseUrl.trim())
            put("headers", buildJsonObject { headers.filter { it.name.isNotBlank() }.forEach { put(it.name.trim(), it.value.trim()) } })
            // An empty field keeps the stored key.
            if (key.isNotEmpty()) put("key", key)
        }
        val target = if (adding) shownName() else saved
        call("POST", "/api/models/provider/$target", body.toString()) { answer ->
            when (answer.status) {
                200 -> {
                    key = ""
                    saved = target
                    val stored = answer.body.obj("provider")
                    keyStored = stored.flag("key_set")
                    keyEnd = stored.text("key_end")
                    page.reload()
                    page.frame.tell(texts["changed"])
                    val test = answer.body.text("test")
                    onSaved(target, test)
                    good = test == "ok"
                    if (test == "ok") {
                        // A key that works: the sheet shows the number of models that the provider lists.
                        call("GET", "/api/models/names/$target") { names ->
                            busy = false
                            val count = names.body.list("names").size
                            result = if (names.status == 200) texts.fill("models_count", "count" to count) else testWord(texts, test)
                        }
                    } else {
                        busy = false
                        result = testWord(texts, test)
                    }
                }
                400, 422 -> {
                    busy = false
                    problem = answer.body.text("problem").ifEmpty { texts["models_refused"] }
                }
                else -> {
                    busy = false
                    problem = failure(answer.status)
                }
            }
        }
    }
    val remove = {
        busy = true
        problem = ""
        val target = saved
        call("DELETE", "/api/models/provider/$target") { answer ->
            busy = false
            when (answer.status) {
                200 -> {
                    page.reload()
                    page.frame.tell(texts["changed"])
                    onRemoved(target)
                }
                400, 422 -> problem = answer.body.text("problem").ifEmpty { texts["models_refused"] }
                else -> problem = failure(answer.status)
            }
        }
    }
    GlassBottomSheet(
        onDismissRequest = onClose,
        show = show,
        backdrop = LocalBackdrop.current,
        title = when {
            !adding -> saved
            !chosen -> texts["models_provider_add"]
            else -> preset?.text("name") ?: formatName(texts, format)
        },
        insideMargin = DpSize(12.dp, 0.dp),
        startAction = {
            // Step two of a new provider goes back to step one; else the button closes the sheet.
            val back = adding && chosen
            GlassIconButton(onClick = { if (back) chosen = false else onClose() }, modifier = Modifier.padding(start = 12.dp)) {
                Icon(
                    painter = rememberSymbolPainter(if (back) MiuixIcons.Symbol.Back else MiuixIcons.Symbol.Close1),
                    contentDescription = texts["back"], tint = MiuixTheme.colorScheme.onSurface,
                )
            }
        },
    ) { padding ->
        Column(
            Modifier.fillMaxWidth().heightIn(max = 640.dp).verticalScroll(rememberScrollState()).padding(padding).padding(bottom = 24.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            if (adding && !chosen) {
                PresetGrid(presetList) { item -> choose(item, item.text("format")) }
                GlassCard(Modifier.fillMaxWidth()) {
                    for (item in FORMATS) ArrowRow(title = formatName(texts, item)) { choose(null, item) }
                }
            } else {
                // The refusal of the server: its text, in the error color, over the fields.
                if (problem.isNotEmpty()) {
                    Text(problem, color = MiuixTheme.colorScheme.error, fontSize = MiuixTheme.textStyles.body2.fontSize, modifier = Modifier.padding(horizontal = 16.dp))
                }
                val custom = adding && preset == null
                GlassCard(Modifier.fillMaxWidth()) {
                    // The page where the owner makes a key: that of the preset, else of the preset with the same host.
                    val keysUrl = (preset ?: samePreset()).text("keys_url")
                    // The key: a password field. With a stored key, the field shows only its last characters, and an
                    // empty field keeps the key.
                    SheetField(
                        key,
                        label = keyLabel(texts, keyStored, keyEnd),
                        keyboard = KeyboardType.Password,
                        secret = true,
                        trailing = if (keysUrl.startsWith("https://")) ({ IconAction(MiuixIcons.Symbol.Link) { namiOpen(keysUrl) } }) else null,
                    ) {
                        key = it.take(512)
                        changed()
                    }
                    if (adding) {
                        NameField(shownName(), texts["models_name"]) {
                            name = it
                            nameTyped = it.isNotEmpty()
                            changed()
                        }
                    }
                    // A provider with no preset has no known base URL: its field is here, not under "Advanced".
                    if (custom) {
                        UrlField(baseUrl, texts) {
                            baseUrl = it
                            urlEdited = true
                            changed()
                        }
                    }
                }
                val ready = !busy && (!adding || shownName().isNotEmpty()) && (baseUrl.isNotBlank() || format == "anthropic-messages")
                TextButton(
                    // A provider that is saved (also a new one after its first save): the button saves the change.
                    text = if (saved.isEmpty()) texts["models_connect"] else texts["save"], enabled = ready, onClick = { save() },
                    colors = ButtonDefaults.textButtonColorsPrimary(),
                    modifier = Modifier.fillMaxWidth().padding(horizontal = 12.dp),
                )
                if (result.isNotEmpty()) {
                    Text(
                        result, textAlign = TextAlign.Center, fontSize = MiuixTheme.textStyles.body2.fontSize,
                        color = if (good) MiuixTheme.colorScheme.primary else MiuixTheme.colorScheme.error,
                        modifier = Modifier.fillMaxWidth().padding(horizontal = 16.dp),
                    )
                }
                GlassCard(Modifier.fillMaxWidth()) {
                    BasicComponent(
                        title = texts["sec_advanced"],
                        onClick = { advanced = !advanced },
                        endActions = {
                            Icon(
                                painter = rememberSymbolPainter(MiuixIcons.Symbol.ChevronForward), contentDescription = null,
                                tint = MiuixTheme.colorScheme.onSurfaceVariantActions,
                                modifier = Modifier.size(16.dp).align(Alignment.CenterVertically).rotate(if (advanced) -90f else 90f),
                            )
                        },
                    )
                    if (advanced) {
                        val formats = endpoints().keys.toList().let { if (format in it) it else it + format }
                        // A preset with one format has no choice of format.
                        if (formats.size > 1) {
                            WindowSpinnerPreference(
                                items = formats.map { DropdownItem(text = formatName(texts, it)) },
                                selectedIndex = formats.indexOf(format).coerceAtLeast(0),
                                title = texts["models_format"],
                                onSelectedIndexChange = { index -> chooseFormat(formats[index]) },
                            )
                        }
                        if (!custom) {
                            UrlField(baseUrl, texts) {
                                baseUrl = it
                                urlEdited = true
                                changed()
                            }
                        }
                        HeadRow(title = texts["models_headers"], actions = {
                            IconAction(MiuixIcons.Symbol.Add, enabled = headers.size < HEADERS_MAX) { headers.add(HeaderLine("", "")) }
                        })
                        headers.forEachIndexed { index, line ->
                            Row(Modifier.fillMaxWidth().padding(start = 12.dp, end = 4.dp, bottom = 8.dp), verticalAlignment = Alignment.CenterVertically) {
                                TextField(
                                    value = line.name,
                                    onValueChange = {
                                        headers[index] = line.copy(name = it.take(64))
                                        changed()
                                    },
                                    label = texts["models_header_name"], useLabelAsPlaceholder = true, singleLine = true,
                                    modifier = Modifier.weight(1f),
                                )
                                Spacer(Modifier.width(8.dp))
                                TextField(
                                    value = line.value,
                                    onValueChange = {
                                        headers[index] = line.copy(value = it.take(200))
                                        changed()
                                    },
                                    label = texts["models_header_value"], useLabelAsPlaceholder = true, singleLine = true,
                                    modifier = Modifier.weight(1f),
                                )
                                IconAction(MiuixIcons.Symbol.Close1) {
                                    headers.removeAt(index)
                                    changed()
                                }
                            }
                        }
                    }
                }
                if (!adding) {
                    GlassCard(Modifier.fillMaxWidth()) {
                        TextButton(
                            text = texts["models_remove"], enabled = !busy, onClick = { asking = true },
                            modifier = Modifier.fillMaxWidth().padding(12.dp),
                        )
                    }
                }
            }
        }
    }
    // A removal cannot be undone: a dialog asks first, and its button has the error color.
    PageDialog(show = asking, title = texts.fill("models_remove_ask", "name" to saved), onDismiss = { asking = false }) {
        DialogButtons(
            texts["back"], texts["models_remove"], risk = true, onBack = { asking = false },
            onDone = {
                asking = false
                remove()
            },
        )
    }
}

/** Step one: the presets in a grid of 2 columns, one glass card each. */
@Composable
private fun PresetGrid(presets: List<JsonElement>, onChoose: (JsonElement) -> Unit) {
    Column(Modifier.fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(10.dp)) {
        presets.chunked(2).forEach { pair ->
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                pair.forEach { item ->
                    GlassCard(
                        modifier = Modifier.weight(1f).height(64.dp),
                        pressFeedbackType = PressFeedbackType.Sink,
                        showIndication = true,
                        onClick = { onChoose(item) },
                    ) {
                        Column(Modifier.fillMaxWidth().weight(1f), verticalArrangement = Arrangement.Center) {
                            Text(
                                item.text("name"), fontWeight = FontWeight.Medium, textAlign = TextAlign.Center,
                                maxLines = 1, modifier = Modifier.fillMaxWidth().padding(horizontal = 8.dp),
                            )
                        }
                    }
                }
                if (pair.size == 1) Spacer(Modifier.weight(1f))
            }
        }
    }
}

/** The name field of a new provider: only the characters of a provider name (model_settings.check_name), so the
 * name is a part of the path as it is. The cursor stays after the last kept character (a plain text field puts
 * it elsewhere when the filter changes the text: "My_Box" became "myox_b"). */
@Composable
private fun NameField(name: String, label: String, onChange: (String) -> Unit) {
    var field by remember { mutableStateOf(TextFieldValue(name, TextRange(name.length))) }
    if (field.text != name) field = TextFieldValue(name, TextRange(name.length))
    TextField(
        value = field,
        onValueChange = { next ->
            val kept = nameText(next.text)
            val cursor = nameText(next.text.take(next.selection.end)).length.coerceAtMost(kept.length)
            field = TextFieldValue(kept, TextRange(cursor))
            onChange(kept)
        },
        label = label, singleLine = true,
        keyboardOptions = KeyboardOptions(autoCorrectEnabled = false),
        modifier = Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 6.dp),
    )
}

/** The base URL field. */
@Composable
private fun UrlField(value: String, texts: Texts, onChange: (String) -> Unit) {
    SheetField(value, texts["models_base_url"], keyboard = KeyboardType.Uri) { onChange(it.take(300)) }
}

/** A field of the sheet: one line, with its label over the text. */
@Composable
private fun SheetField(
    value: String,
    label: String,
    keyboard: KeyboardType = KeyboardType.Text,
    secret: Boolean = false,
    trailing: (@Composable () -> Unit)? = null,
    onChange: (String) -> Unit,
) {
    TextField(
        value = value, onValueChange = onChange, label = label, singleLine = true,
        keyboardOptions = KeyboardOptions(keyboardType = keyboard, autoCorrectEnabled = false),
        visualTransformation = if (secret) PasswordVisualTransformation() else VisualTransformation.None,
        trailingIcon = trailing,
        modifier = Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 6.dp),
    )
}
