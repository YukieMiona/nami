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
import top.yukonga.miuix.kmp.basic.SmallTitle
import top.yukonga.miuix.kmp.basic.Text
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
    /** Send a change; the last argument gets the status of the answer. */
    val post: (String, String, (Int) -> Unit) -> Unit,
    /** Load GET /api/models again (after a change of a provider: the orders then see it). */
    val reload: () -> Unit,
) {
    /** What the page shows for a provider (`label` of GET /api/models); a change posts the name. */
    fun label(name: String): String = provider(name).text("label").ifEmpty { name }

    /** The name of the model of an entry: its own, or the model of its provider. */
    fun model(entry: JsonElement?): String = entry.text("model").ifEmpty { provider(entry.text("provider")).text("model") }

    private fun provider(name: String): JsonElement? = data.list("providers").firstOrNull { it.text("name") == name }
}

/** The last answer of GET /api/models: the page of a use shows at once, and loads it again. */
private var lastModels: JsonElement? = null

/** The uses with the model that answers each one first, and the providers; or the page of the use `name`. */
@Composable
fun ModelsPage(frame: Frame, name: String) {
    val texts = frame.texts
    var data by remember { mutableStateOf(lastModels) }
    var problem by remember { mutableStateOf<Int?>(null) }
    var loads by remember { mutableStateOf(0) }
    var names by remember { mutableStateOf(mapOf<String, List<String>>()) }
    // Each tap on "Add a model" gets a new sheet.
    var shown by remember { mutableStateOf(false) }
    var opened by remember { mutableStateOf(0) }
    LaunchedEffect(loads) {
        call("GET", "/api/models") { answer ->
            when {
                answer.status == 200 -> {
                    data = answer.body
                    lastModels = answer.body
                }
                data == null -> problem = answer.status
                else -> frame.tell(failure(answer.status))
            }
        }
    }
    if (data == null) {
        Waiting(problem) { problem = null; loads += 1 }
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
        post = { path, body, done ->
            call("POST", path, body) { answer ->
                frame.tell(
                    when (answer.status) {
                        200 -> texts["changed"]
                        400, 422 -> texts["models_refused"]
                        else -> failure(answer.status)
                    },
                )
                loads += 1
                // An order that is set here takes the effect from a setting of the reply model: its row tells it.
                frame.reload()
                done(answer.status)
            }
        },
        reload = { loads += 1 },
    )
    val use = data.list("uses").firstOrNull { it.text("use") == name }
    if (use == null) {
        PageColumn {
            SmallTitle(texts["models_uses"])
            PageCard {
                for (item in data.list("uses")) {
                    ArrowRow(title = item.text("title"), actions = { Value(page.model(item.list("order").firstOrNull())) }) {
                        frame.open(MODELS_PAGE + "/" + item.text("use"))
                    }
                }
            }
            ProvidersCard(page)
        }
        return
    }
    LaunchedEffect(use.text("title")) { frame.name(use.text("title")) }
    PageColumn {
        UseOrder(page, use) {
            opened += 1
            shown = true
        }
        // How the reply model writes: the settings of the table that belong to this use.
        val group = frame.settings.list("groups").firstOrNull { it.text("name") == "models" }
        if (name == "reply" && group != null) {
            SmallTitle(group.text("title"))
            GroupPage(frame, group)
        }
    }
    // The late answer of a sheet that was closed before must not close the sheet that is open now.
    val mine = opened
    key(opened) { AddModelSheet(page, use, shown) { if (mine == opened) shown = false } }
}

private fun usePath(use: JsonElement): String = "/api/models/use/" + use.text("use")

private fun orderBody(order: List<JsonElement>): String = buildJsonObject { put("order", JsonArray(order)) }.toString()

/** The models of a use in their order: the first one in a card, and the ones that take over when it fails in the next. */
@Composable
private fun UseOrder(page: ModelsFrame, use: JsonElement, onAdd: () -> Unit) {
    val texts = page.texts
    val order = use.list("order")
    val path = usePath(use)
    val send = { next: List<JsonElement> -> page.post(path, orderBody(next)) {} }
    // An order that was set here: the sign beside the title puts the order of the old settings back.
    val reset: (@Composable () -> Unit)? = if (use.flag("own")) {
        ({ TitleAction(MiuixIcons.Symbol.Reset) { page.post(path, """{"reset": true}""") {} } })
    } else {
        null
    }
    val row: @Composable (Int) -> Unit = { index ->
        BasicComponent(
            title = page.label(order[index].text("provider")),
            summary = page.model(order[index]).ifEmpty { null },
            insideMargin = PaddingValues(start = 16.dp, top = 8.dp, end = 8.dp, bottom = 8.dp),
            endActions = {
                // miuix has a chevron to the side only: turned, it points up or down.
                IconAction(MiuixIcons.Symbol.ChevronForward, enabled = index > 0, turn = -90f) { send(moved(order, index, index - 1)) }
                IconAction(MiuixIcons.Symbol.ChevronForward, enabled = index < order.size - 1, turn = 90f) { send(moved(order, index, index + 1)) }
                IconAction(MiuixIcons.Symbol.Close1, enabled = order.size > 1) { send(order.filterIndexed { at, _ -> at != index }) }
            },
        )
    }
    // The note of the use: what it is for, and where its order comes from.
    NotedTitle(texts["models_first"], use.text("about") + "\n" + (if (use.flag("own")) texts["models_own"] else texts["models_from_old"]), reset)
    if (order.isNotEmpty()) PageCard { row(0) }
    // No row that adds one when the order is full, or when each provider is in it as often as it can be.
    val more = order.size < page.data.long("order_max") && freeProviders(page, use).isNotEmpty()
    if (order.size < 2 && !more) return
    SmallTitle(texts["models_next"])
    PageCard {
        for (index in 1 until order.size) row(index)
        if (more) ArrowRow(title = texts["models_add"], onClick = onAdd)
    }
}

/** The providers that a new entry of `use` can name (the rules of `model_settings.parse_order`): the main and the
 * backup model are in an order one time at most, the backup only behind the main one and not for images. */
private fun freeProviders(page: ModelsFrame, use: JsonElement): List<JsonElement> {
    val used = use.list("order").map { it.text("provider") }
    return page.data.list("providers").filter {
        when (val name = it.text("name")) {
            "primary" -> name !in used
            "fallback" -> name !in used && "primary" in used && use.text("use") != "vision"
            else -> true
        }
    }
}

/** The sheet that adds a model to a use: the provider, then its model (from the model list of the provider when
 * it gave one, else a text field). It stays open until the server takes the change. */
@Composable
private fun AddModelSheet(page: ModelsFrame, use: JsonElement, show: Boolean, onClose: () -> Unit) {
    val texts = page.texts
    // The sheet keeps the content of its first composition: what can change after it is read through a state
    // (the model names arrive after the sheet is open).
    val pageNow by rememberUpdatedState(page)
    val useNow by rememberUpdatedState(use)
    var picked by remember { mutableStateOf("") }
    var typed by remember { mutableStateOf("") }
    var busy by remember { mutableStateOf(false) }
    var problem by remember { mutableStateOf("") }
    GlassBottomSheet(
        onDismissRequest = onClose, show = show, backdrop = LocalBackdrop.current, title = texts["models_add"], insideMargin = DpSize(12.dp, 0.dp),
        startAction = {
            GlassIconButton(onClick = onClose, modifier = Modifier.padding(start = 12.dp)) {
                Icon(painter = rememberSymbolPainter(MiuixIcons.Symbol.Close1), contentDescription = texts["back"], tint = MiuixTheme.colorScheme.onSurface)
            }
        },
    ) { padding ->
        val providers = freeProviders(pageNow, useNow)
        val at = providers.indexOfFirst { it.text("name") == picked }.coerceAtLeast(0)
        val provider = providers.getOrNull(at)
        val name = provider.text("name")
        val listed = pageNow.names[name]
        // The choices of a list: "" is the model of the provider (when it has one), and a name that was typed stays one.
        val models = if (listed.isNullOrEmpty()) emptyList() else buildList {
            if (provider.text("model").isNotEmpty()) add("")
            if (typed.isNotBlank() && typed.trim() !in listed) add(typed.trim())
            addAll(listed)
        }
        // The one value that the sheet shows and sends.
        val model = if (models.isEmpty() || typed.trim() in models) typed.trim() else models.first()
        val order = useNow.list("order")
        val ready = !busy && provider != null && (model.isNotEmpty() || provider.text("model").isNotEmpty()) &&
            order.size < pageNow.data.long("order_max") && order.none { it.text("provider") == name && it.text("model") == model }
        Column(Modifier.fillMaxWidth().padding(padding).padding(bottom = 24.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
            if (problem.isNotEmpty()) {
                Text(problem, color = MiuixTheme.colorScheme.error, fontSize = MiuixTheme.textStyles.body2.fontSize, modifier = Modifier.padding(horizontal = 16.dp))
            }
            GlassCard(Modifier.fillMaxWidth()) {
                // A window spinner: its list is above the sheet (a list in the popup host is drawn under it).
                WindowSpinnerPreference(
                    items = providers.map { DropdownItem(text = pageNow.label(it.text("name"))) },
                    selectedIndex = at,
                    title = texts["models_provider"],
                    onSelectedIndexChange = {
                        picked = providers[it].text("name")
                        typed = ""
                        problem = ""
                    },
                )
                if (models.isNotEmpty()) {
                    WindowSpinnerPreference(
                        items = models.map { DropdownItem(text = it.ifEmpty { texts["models_model_default"] }) },
                        selectedIndex = models.indexOf(model),
                        title = texts["models_model"],
                        onSelectedIndexChange = { typed = models[it] },
                    )
                } else {
                    TextField(
                        value = typed, onValueChange = { typed = it.take(120) }, label = texts["models_model"],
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
                enabled = ready,
                onClick = {
                    // The fallback stays the last entry (the check of the server wants it there).
                    val place = if (order.lastOrNull().text("provider") == "fallback") order.size - 1 else order.size
                    val next = order.toMutableList()
                    next.add(place, buildJsonObject { put("provider", name); put("model", model) })
                    busy = true
                    pageNow.post(usePath(useNow), orderBody(next)) { status ->
                        busy = false
                        when (status) {
                            200 -> onClose()
                            400, 422 -> problem = texts["models_refused"]
                            else -> problem = failure(status)
                        }
                    }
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
