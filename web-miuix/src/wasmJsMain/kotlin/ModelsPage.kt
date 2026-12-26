// The page Models of the tab Settings: for each use the models in
// their order, and the model providers. The data is GET /api/models. A change of an order is
// POST /api/models/use/<use> {"order": [...]}. The card of the providers is in Providers.kt: the owner
// adds, changes and removes a provider of the control app there; the others are read-only.
// The note of the page is behind the (i) button of the top bar (Main.kt), the note of a card behind the (i)
// button beside its title.
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.DpSize
import androidx.compose.ui.unit.dp
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import top.yukonga.miuix.kmp.basic.BasicComponent
import top.yukonga.miuix.kmp.basic.ButtonDefaults
import top.yukonga.miuix.kmp.basic.DropdownItem
import top.yukonga.miuix.kmp.basic.Icon
import top.yukonga.miuix.kmp.basic.TextButton
import top.yukonga.miuix.kmp.basic.TextField
import top.yukonga.miuix.kmp.glass.GlassBottomSheet
import top.yukonga.miuix.kmp.glass.GlassCard
import top.yukonga.miuix.kmp.glass.GlassIconButton
import top.yukonga.miuix.kmp.icon.MiuixIcons
import top.yukonga.miuix.kmp.icon.symbol.Close1
import top.yukonga.miuix.kmp.icon.symbol.CallOutMenu
import top.yukonga.miuix.kmp.icon.symbol.ChevronForward
import top.yukonga.miuix.kmp.icon.symbol.Reset
import top.yukonga.miuix.kmp.preference.WindowSpinnerPreference
import top.yukonga.miuix.kmp.symbol.rememberSymbolPainter
import top.yukonga.miuix.kmp.theme.MiuixTheme

/** The name of the page in the frame (no group of the settings table has this name). */
const val MODELS_PAGE = "model_page"

/** What the cards of the page share: the texts, the answer of GET /api/models, and the calls. */
internal class ModelsFrame(
    val frame: Frame,
    val texts: Texts,
    val data: JsonElement?,
    /** The model names of each provider that the page asked for; an empty list: the provider gave none. */
    val names: Map<String, List<String>>,
    val askNames: (String) -> Unit,
    val post: (String, String) -> Unit,
    /** Load GET /api/models again (after a change of a provider: the orders then see it). */
    val reload: () -> Unit,
) {
    /** What the page shows for a provider (`label` of GET /api/models); a change posts the name. */
    fun label(name: String): String = data.list("providers").firstOrNull { it.text("name") == name }.text("label").ifEmpty { name }
}

@Composable
fun ModelsPage(frame: Frame) {
    val texts = frame.texts
    var data by remember { mutableStateOf<JsonElement?>(null) }
    var problem by remember { mutableStateOf<Int?>(null) }
    var loads by remember { mutableStateOf(0) }
    var names by remember { mutableStateOf(mapOf<String, List<String>>()) }
    // The use that the sheet adds a model to, and a count: each tap gets a new sheet.
    var adding by remember { mutableStateOf("") }
    var shown by remember { mutableStateOf(false) }
    var opened by remember { mutableStateOf(0) }
    LaunchedEffect(loads) {
        call("GET", "/api/models") { answer ->
            when {
                answer.status == 200 -> data = answer.body
                data == null -> problem = answer.status
                else -> frame.tell("(${answer.status})")
            }
        }
    }
    if (data == null) {
        Waiting(problem)
        return
    }
    val page = ModelsFrame(
        frame = frame,
        texts = texts,
        data = data,
        names = names,
        askNames = { provider ->
            call("GET", "/api/models/names/$provider") { answer ->
                val got = if (answer.status == 200) answer.body.list("names").map { (it as? JsonPrimitive)?.content ?: "" } else emptyList()
                names = names + (provider to got.filter { it.isNotEmpty() })
                // No list: the field for a typed name stays, and the card of the result tells it.
                if (got.none { it.isNotEmpty() }) frame.tell(texts["models_names_failed"])
            }
        },
        post = { path, body ->
            call("POST", path, body) { answer ->
                frame.tell(
                    when (answer.status) {
                        200 -> texts["changed"]
                        400, 422 -> texts["models_refused"]
                        else -> "(${answer.status})"
                    },
                )
                loads += 1
            }
        },
        reload = { loads += 1 },
    )
    PageColumn {
        for (use in data.list("uses")) {
            UseCard(page, use) {
                adding = use.text("use")
                opened += 1
                shown = true
            }
        }
        ProvidersCard(page)
    }
    val use = data.list("uses").firstOrNull { it.text("use") == adding } ?: return
    key(opened) { AddModelSheet(page, use, shown) { shown = false } }
}

private fun usePath(use: JsonElement): String = "/api/models/use/" + use.text("use")

private fun orderBody(order: List<JsonElement>): String = buildJsonObject { put("order", JsonArray(order)) }.toString()

@Composable
private fun UseCard(page: ModelsFrame, use: JsonElement, onAdd: () -> Unit) {
    val texts = page.texts
    val order = use.list("order")
    val path = usePath(use)
    val send = { next: List<JsonElement> -> page.post(path, orderBody(next)) }
    // An order that was set here: the sign beside the title puts the order of the old settings back.
    val reset: (@Composable () -> Unit)? = if (use.flag("own")) {
        ({ TitleAction(MiuixIcons.Symbol.Reset) { page.post(path, """{"reset": true}""") } })
    } else {
        null
    }
    // The note of the use: what it is for, and where its order comes from.
    NotedTitle(use.text("title"), use.text("about") + "\n" + (if (use.flag("own")) texts["models_own"] else texts["models_from_old"]), reset)
    PageCard {
        // One row for each model, in the order of the list: the provider, its model when the entry names one,
        // and the signs up, down and remove.
        order.forEachIndexed { index, entry ->
            BasicComponent(
                title = page.label(entry.text("provider")),
                summary = entry.text("model").ifEmpty { null },
                insideMargin = PaddingValues(start = 16.dp, top = 8.dp, end = 8.dp, bottom = 8.dp),
                endActions = {
                    // miuix has a chevron to the side only: turned, it points up or down.
                    IconAction(MiuixIcons.Symbol.ChevronForward, enabled = index > 0, turn = -90f) { send(moved(order, index, index - 1)) }
                    IconAction(MiuixIcons.Symbol.ChevronForward, enabled = index < order.size - 1, turn = 90f) { send(moved(order, index, index + 1)) }
                    IconAction(MiuixIcons.Symbol.Close1, enabled = order.size > 1) { send(order.filterIndexed { at, _ -> at != index }) }
                },
            )
        }
        if (order.size < page.data.long("order_max")) ArrowRow(title = texts["models_add"], onClick = onAdd)
    }
}

/** The sheet that adds a model to a use: the provider, then its model (from the model list of the provider when
 * it gave one, else a text field). */
@Composable
private fun AddModelSheet(page: ModelsFrame, use: JsonElement, show: Boolean, onClose: () -> Unit) {
    val texts = page.texts
    // The sheet keeps the content of its first composition: what can change after it is read through a state
    // (the model names arrive after the sheet is open).
    val pageNow by rememberUpdatedState(page)
    val useNow by rememberUpdatedState(use)
    var provider by remember { mutableStateOf(0) }
    var model by remember { mutableStateOf("") }
    GlassBottomSheet(
        onDismissRequest = onClose, show = show, backdrop = LocalBackdrop.current, title = texts["models_add"], insideMargin = DpSize(12.dp, 0.dp),
        startAction = {
            GlassIconButton(onClick = onClose, modifier = Modifier.padding(start = 12.dp)) {
                Icon(painter = rememberSymbolPainter(MiuixIcons.Symbol.Close1), contentDescription = texts["back"], tint = MiuixTheme.colorScheme.onSurface)
            }
        },
    ) { padding ->
        val providers = pageNow.data.list("providers").map { it.text("name") }
        val name = providers.getOrNull(provider) ?: ""
        val listed = pageNow.names[name]
        Column(Modifier.fillMaxWidth().padding(padding).padding(bottom = 24.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
            GlassCard(Modifier.fillMaxWidth()) {
                // A window spinner: its list is above the sheet (a list in the popup host is drawn under it).
                WindowSpinnerPreference(
                    items = providers.map { DropdownItem(text = pageNow.label(it)) },
                    selectedIndex = provider,
                    title = texts["models_provider"],
                    onSelectedIndexChange = {
                        provider = it
                        model = ""
                    },
                )
                if (!listed.isNullOrEmpty()) {
                    WindowSpinnerPreference(
                        items = (listOf(texts["models_model_default"]) + listed).map { DropdownItem(text = it) },
                        selectedIndex = listed.indexOf(model) + 1,
                        title = texts["models_model"],
                        onSelectedIndexChange = { model = if (it == 0) "" else listed[it - 1] },
                    )
                } else {
                    TextField(
                        value = model, onValueChange = { model = it.take(120) }, label = texts["models_model"],
                        useLabelAsPlaceholder = true, singleLine = true,
                        // The model list of the provider was not asked for yet: the sign of a list asks for it, and a
                        // list of names takes the place of this field.
                        trailingIcon = if (listed == null) ({ IconAction(MiuixIcons.Symbol.CallOutMenu) { pageNow.askNames(name) } }) else null,
                        modifier = Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 6.dp),
                    )
                }
            }
            TextButton(
                text = texts["models_add_confirm"],
                enabled = name.isNotEmpty(),
                onClick = {
                    val order = useNow.list("order")
                    // The fallback stays the last entry (the check of the server wants it there).
                    val at = if (order.lastOrNull().text("provider") == "fallback") order.size - 1 else order.size
                    val next = order.toMutableList()
                    next.add(at, buildJsonObject { put("provider", name); put("model", model.trim()) })
                    pageNow.post(usePath(useNow), orderBody(next))
                    onClose()
                },
                colors = ButtonDefaults.textButtonColorsPrimary(),
                modifier = Modifier.fillMaxWidth().padding(horizontal = 12.dp),
            )
        }
    }
}

/** `order` with the entry at `from` moved to `to`. */
private fun moved(order: List<JsonElement>, from: Int, to: Int): List<JsonElement> {
    val next = order.toMutableList()
    next.add(to, next.removeAt(from))
    return next
}
