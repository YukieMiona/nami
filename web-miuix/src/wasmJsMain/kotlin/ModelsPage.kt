// The page Models of the tab Settings: for each use the models in
// their order, and the model providers. The data is GET /api/models. A change of an order is
// POST /api/models/use/<use> {"order": [...]}. The card of the providers is in Providers.kt: the owner
// adds, changes and removes a provider of the control app there; the others are read-only.
// The note of the page is behind the (i) button of the top bar (Main.kt), the note of a card behind the (i)
// button beside its title.
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import top.yukonga.miuix.kmp.basic.BasicComponent
import top.yukonga.miuix.kmp.basic.TextButton
import top.yukonga.miuix.kmp.basic.TextField
import top.yukonga.miuix.kmp.icon.MiuixIcons
import top.yukonga.miuix.kmp.icon.symbol.Close1
import top.yukonga.miuix.kmp.icon.symbol.CallOutMenu
import top.yukonga.miuix.kmp.icon.symbol.ChevronForward
import top.yukonga.miuix.kmp.icon.symbol.Reset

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
    var loads by remember { mutableStateOf(0) }
    var names by remember { mutableStateOf(mapOf<String, List<String>>()) }
    LaunchedEffect(loads) {
        call("GET", "/api/models") { answer ->
            if (answer.status == 200) data = answer.body else frame.tell("(${answer.status})")
        }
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
    for (use in data.list("uses")) UseCard(page, use)
    if (data != null) ProvidersCard(page)
}

@Composable
private fun UseCard(page: ModelsFrame, use: JsonElement) {
    val texts = page.texts
    val order = use.list("order")
    val path = "/api/models/use/" + use.text("use")
    val send = { next: List<JsonElement> -> page.post(path, buildJsonObject { put("order", JsonArray(next)) }.toString()) }
    // The note of the use: what it is for, and where its order comes from.
    NotedTitle(use.text("title"), use.text("about") + "\n" + (if (use.flag("own")) texts["models_own"] else texts["models_from_old"]))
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
        // The row that adds a model: the provider, then its model (from the model list of the provider
        // when it gave one, else a text field).
        val providers = page.data.list("providers").map { it.text("name") }
        var provider by remember(providers) { mutableStateOf(0) }
        var model by remember(providers, provider) { mutableStateOf("") }
        val name = providers.getOrNull(provider) ?: ""
        ChoiceRow(title = texts["models_provider"], items = providers.map { page.label(it) }, selected = provider) { provider = it }
        val listed = page.names[name]
        if (!listed.isNullOrEmpty()) {
            ChoiceRow(title = texts["models_model"], items = listOf(texts["models_model_default"]) + listed, selected = listed.indexOf(model) + 1) {
                model = if (it == 0) "" else listed[it - 1]
            }
        } else {
            TextField(
                value = model, onValueChange = { model = it.take(120) }, label = texts["models_model"],
                useLabelAsPlaceholder = true, singleLine = true,
                // The model list of the provider was not asked for yet: the sign of a list asks for it, and a
                // list of names takes the place of this field.
                trailingIcon = if (listed == null) ({ IconAction(MiuixIcons.Symbol.CallOutMenu) { page.askNames(name) } }) else null,
                modifier = Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 4.dp),
            )
        }
        Row(Modifier.padding(horizontal = 16.dp, vertical = 8.dp), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            TextButton(
                text = texts["models_add"],
                enabled = name.isNotEmpty() && order.size < page.data.long("order_max"),
                onClick = {
                    // The fallback stays the last entry (the check of the server wants it there).
                    val at = if (order.lastOrNull().text("provider") == "fallback") order.size - 1 else order.size
                    val next = order.toMutableList()
                    next.add(at, buildJsonObject { put("provider", name); put("model", model.trim()) })
                    send(next)
                },
            )
            // An order that was set here: the sign puts the order of the old settings back.
            if (use.flag("own")) IconAction(MiuixIcons.Symbol.Reset) { page.post(path, """{"reset": true}""") }
        }
    }
}

/** `order` with the entry at `from` moved to `to`. */
private fun moved(order: List<JsonElement>, from: Int, to: Int): List<JsonElement> {
    val next = order.toMutableList()
    next.add(to, next.removeAt(from))
    return next
}
