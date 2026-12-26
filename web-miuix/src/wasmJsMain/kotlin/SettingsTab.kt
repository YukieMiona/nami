// The tab Settings: the settings that wait for a restart, then a row for each page: the groups of the settings
// table, the models (ModelsPage.kt; it has the group of the reply model too) and about. The language and the restart
// are rows of the tab.
// A change is POST /api/settings/<KEY> {"value": ...} or {"reset": true}; the frame loads the data again.
import androidx.compose.animation.AnimatedVisibility
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.RowScope
import androidx.compose.foundation.layout.padding
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import top.yukonga.miuix.kmp.basic.SmallTitle
import top.yukonga.miuix.kmp.basic.Text
import top.yukonga.miuix.kmp.basic.TextButton
import top.yukonga.miuix.kmp.icon.MiuixIcons
import top.yukonga.miuix.kmp.icon.symbol.CoolFeatures
import top.yukonga.miuix.kmp.icon.symbol.Financial
import top.yukonga.miuix.kmp.icon.symbol.Info
import top.yukonga.miuix.kmp.icon.symbol.Log1
import top.yukonga.miuix.kmp.icon.symbol.Messages
import top.yukonga.miuix.kmp.icon.symbol.Notifications
import top.yukonga.miuix.kmp.icon.symbol.Processor
import top.yukonga.miuix.kmp.icon.symbol.Reset
import top.yukonga.miuix.kmp.icon.symbol.Smile
import top.yukonga.miuix.kmp.symbol.VariableSymbol

/** The name of the page About in the frame (no group of the settings table has this name). */
const val ABOUT_PAGE = "about_page"

/** A question before a change: its text, the text of the button that does it, and `destroys`: the change
 * takes something away for good (the button is then in the error color). */
class Question(val text: String, val button: String, val destroys: Boolean, val action: () -> Unit)

/** What the frame gives a tab: the data of GET /api/settings, its texts,
 * and the calls of the frame (`name`: the name of the page, for the top bar). */
class Frame(
    val settings: JsonElement?,
    val texts: Texts,
    val reload: () -> Unit,
    val tell: (String) -> Unit,
    val open: (String?) -> Unit,
    val name: (String) -> Unit,
    /** A dialog with a question, the text of its button and what a tap on it does. */
    val ask: (Question) -> Unit,
)

/** Give the title of this page to the top bar. The bar forgets the titles when the language changes, so the page gives
 * its title again then, also when it is the same in the new language (the name of a group). */
@Composable
fun PageTitle(frame: Frame, title: String) {
    LaunchedEffect(frame.texts.language, title) { frame.name(title) }
}

@Composable
fun SettingsTab(frame: Frame, page: String?) {
    val groups = frame.settings.list("groups")
    val group = groups.firstOrNull { it.text("name") == page }
    // The page Models and the pages of its uses have their own column: they wait for their data first.
    if (page != null && page.substringBefore('/') == MODELS_PAGE) {
        ModelsPage(frame, page.substringAfter('/', ""))
        return
    }
    PageColumn {
        when {
            // The About text names the fonts of the app (their licenses ask for it).
            page == ABOUT_PAGE -> PageCard { Text(frame.texts["about_text"], Modifier.padding(16.dp)) }
            group != null -> GroupPage(frame, group)
            else -> SettingsHome(frame, groups)
        }
    }
}

@Composable
private fun SettingsHome(frame: Frame, groups: List<JsonElement>) {
    val texts = frame.texts
    val title = { name: String -> groups.firstOrNull { it.text("name") == name }.text("title") }
    val group: @Composable (String, VariableSymbol, Tint) -> Unit = { name, icon, tint ->
        IconRow(icon, tint, title(name)) { frame.open(name) }
    }
    Pending(frame)
    // Each row opens a page; a control is on the page of its thing. The first card is about her, the second about
    // the models that she uses, the third about the program.
    PageCard {
        group("conversation", MiuixIcons.Symbol.Messages, Tint.Blue)
        group("proactive", MiuixIcons.Symbol.Notifications, Tint.Pink)
        group("stickers", MiuixIcons.Symbol.Smile, Tint.Gold)
        group("abilities", MiuixIcons.Symbol.CoolFeatures, Tint.Purple)
    }
    PageCard {
        IconRow(MiuixIcons.Symbol.Processor, Tint.Teal, texts["models_row"]) { frame.open(MODELS_PAGE) }
        group("cost", MiuixIcons.Symbol.Financial, Tint.Green)
    }
    PageCard {
        group("logging", MiuixIcons.Symbol.Log1, Tint.Teal)
        IconRow(MiuixIcons.Symbol.Info, Tint.Blue, texts["row_about"]) { frame.open(ABOUT_PAGE) }
    }
    PageCard {
        val languages = frame.settings.list("languages")
        val codes = languages.map { it.text("code") }
        ChoiceRow(
            title = texts["language"],
            items = languages.map { plain(it.text("label")) },
            selected = codes.indexOf(frame.settings.text("language")).coerceAtLeast(0),
        ) { index ->
            val body = buildJsonObject { put("language", codes[index]) }.toString()
            call("POST", "/api/language", body) { answer -> frame.tell(result(texts, answer)); frame.reload() }
        }
        ArrowRow(title = texts["row_restart"], onClick = { askRestart(frame) })
    }
}

/** The settings that wait for a restart, with the restart button. Nothing when none waits. */
@Composable
fun Pending(frame: Frame) {
    val waiting = frame.settings.list("waiting").map { (it as? JsonPrimitive)?.content ?: "" }
    if (waiting.isEmpty()) return
    val names = frame.settings.list("groups").flatMap { it.list("settings") }.associate { it.text("key") to it.text("name") }
    PageCard {
        Text(
            frame.texts.fill("pending", "count" to waiting.size, "names" to waiting.joinToString(", ") { names[it] ?: it }),
            Modifier.padding(16.dp),
        )
        TextButton(text = frame.texts["row_restart"], onClick = { askRestart(frame) }, modifier = Modifier.padding(16.dp))
    }
}

private fun askRestart(frame: Frame) {
    frame.ask(Question(frame.texts["restart_ask"], frame.texts["row_restart"], destroys = false) {
        call("POST", "/api/restart") { answer -> frame.tell(if (answer.status == 200) frame.texts["restarting"] else failure(answer.status)) }
    })
}

/** The settings of one group: a card for each part, with the title of the part. */
@Composable
fun GroupPage(frame: Frame, group: JsonElement?) {
    val settings = group.list("settings")
    val on = settings.filter { it.text("stored") == "true" || it.number("stored") > 0 }.map { it.text("key") }
    for ((_, rows) in settings.groupBy { it.text("part") }) {
        if (rows.first().text("part").isNotEmpty()) SmallTitle(rows.first().text("part_title"))
        PageCard {
            for (setting in rows) {
                val above = setting.text("under")
                // A row that has an effect only with the row above it: farther right, and not there while that one is off.
                if (above.isEmpty()) SettingRow(frame, setting)
                else AnimatedVisibility(visible = above in on) { Box(Modifier.padding(start = 16.dp)) { SettingRow(frame, setting) } }
            }
        }
    }
}

private fun send(frame: Frame, key: String, body: String) {
    call("POST", "/api/settings/$key", body) { answer -> told(frame, answer) }
}

/** Tell the result of a change, and load the settings again. */
private fun told(frame: Frame, answer: Answer) {
    frame.tell(if (answer.status == 200 && answer.body.flag("waits")) frame.texts["stored_for_restart"] else result(frame.texts, answer))
    frame.reload()
}

fun result(texts: Texts, answer: Answer): String = when (answer.status) {
    200 -> texts["changed"]
    400, 422 -> texts["refused"]
    else -> failure(answer.status)
}

@Composable
private fun SettingRow(frame: Frame, setting: JsonElement) {
    val texts = frame.texts
    val key = setting.text("key")
    val kind = setting.text("kind")
    // On the page of its group a setting can have a shorter name: the title of the page says the rest.
    val title = setting.text("short").ifEmpty { setting.text("name") }
    // The note of the row, behind its (i) button: what the setting does, and a restart that it needs. The
    // limits of a number are in its dialog.
    val note = listOf(setting.text("about"), if (setting.flag("live")) "" else texts["needs_restart"]).filter { it.isNotEmpty() }.joinToString("\n")
    // A model setting that has no effect now (the page Models gives the order): this stays on the page.
    val state = if (setting.text("replaced_by").isEmpty()) null else texts["replaced"]
    val changed = setting.flag("overridden")
    val reset = { send(frame, key, """{"reset": true}""") }
    val resetAction: (@Composable RowScope.() -> Unit)? = if (changed) ({ IconAction(MiuixIcons.Symbol.Reset, onClick = reset) }) else null
    when (kind) {
        "bool" -> SwitchRow(
            title = title, checked = setting.text("stored") == "true", note = note, state = state, actions = resetAction,
        ) { on -> send(frame, key, buildJsonObject { put("value", on) }.toString()) }
        "choice" -> {
            // A value that is not the start value: the list has the start value as its last entry.
            val choices = setting.list("choices").map { (it as? JsonPrimitive)?.content ?: "" }
            // The words of the values, in the same order: the row shows these and posts the value.
            val labels = setting.list("labels").map { plain((it as? JsonPrimitive)?.content ?: "") }
            ChoiceRow(
                title = title,
                items = if (changed) labels + texts["start_value"] else labels,
                selected = choices.indexOfFirst { it.equals(setting.text("stored"), ignoreCase = true) }.coerceAtLeast(0),
                note = note, state = state,
            ) { index ->
                if (index < choices.size) send(frame, key, buildJsonObject { put("value", choices[index]) }.toString()) else reset()
            }
        }
        "int", "float" -> NumberRow(
            frame = frame,
            title = title,
            stored = setting.text("stored"),
            decimal = kind == "float",
            note = note, state = state,
            limits = texts.fill("limits", "low" to setting.text("low"), "high" to setting.text("high")),
            actions = { if (changed) IconAction(MiuixIcons.Symbol.Reset, onClick = reset) },
        ) { typed ->
            val value = typed.trim().toDoubleOrNull()
            // A decimal for a whole number is refused here, as the server refuses it.
            if (value == null || value.isNaN() || value.isInfinite() || (kind == "int" && value != kotlin.math.floor(value))) {
                frame.tell(texts["refused"])
            } else {
                val json = if (kind == "int") JsonPrimitive(value.toLong()) else JsonPrimitive(value)
                send(frame, key, buildJsonObject { put("value", json) }.toString())
            }
        }
        // The time zone, the one text of the table: with none, the row shows the fixed clock that she uses (`fixed`), and the
        // field starts with the zone of this device.
        "text" -> TextRow(
            frame = frame,
            title = title,
            stored = setting.text("stored"),
            shown = setting.text("stored").ifEmpty { setting.text("fixed") },
            start = namiZone(),
            note = note, state = state,
            actions = { if (changed) IconAction(MiuixIcons.Symbol.Reset, onClick = reset) },
        ) { typed, done ->
            call("POST", "/api/settings/$key", buildJsonObject { put("value", typed) }.toString()) { answer ->
                when (answer.status) {
                    200 -> { done(null); told(frame, answer) }
                    400, 422 -> done(texts["zone_unknown"])
                    else -> done(failure(answer.status))
                }
            }
        }
        "topics" -> {
            HeadRow(title = title, note = note, state = state, actions = resetAction)
            // The stored value of a topics setting is a list of names.
            val have = setting.list("stored").map { (it as? JsonPrimitive)?.content ?: "" }
            val all = "all" in have
            val choices = setting.list("choices").map { (it as? JsonPrimitive)?.content ?: "" }
            for (topic in choices) {
                SwitchRow(title = topic, checked = all || topic in have) { on ->
                    val next = choices.filter { name -> if (name == topic) on else all || name in have }
                    send(frame, key, buildJsonObject { put("value", JsonArray(next.map { JsonPrimitive(it) })) }.toString())
                }
            }
        }
        else -> ValueRow(setting.text("name"), setting.text("stored"))
    }
}
