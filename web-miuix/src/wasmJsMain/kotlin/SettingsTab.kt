// The tab Settings: the settings that wait for a restart, the row of the page
// Models (ModelsPage.kt), a row for each group of the settings table (a row opens the page of the group),
// the language of the app, about (a page of its own).
// A change is POST /api/settings/<KEY> {"value": ...} or {"reset": true}; the frame loads the data again.
import androidx.compose.foundation.layout.RowScope
import androidx.compose.foundation.layout.padding
import androidx.compose.runtime.Composable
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
import top.yukonga.miuix.kmp.icon.symbol.Reset

/** The name of the page About in the frame (no group of the settings table has this name). */
const val ABOUT_PAGE = "about_page"

/** What the frame gives a tab: the data of GET /api/settings, its texts,
 * and the calls of the frame (`name`: the name of the open chat, for the top bar). */
class Frame(
    val settings: JsonElement?,
    val texts: Texts,
    val reload: () -> Unit,
    val tell: (String) -> Unit,
    val open: (String?) -> Unit,
    val name: (String) -> Unit,
    /** A dialog with a question: the text of its button, and what a tap on that button does. */
    val ask: (String, String, () -> Unit) -> Unit,
)

@Composable
fun SettingsTab(frame: Frame, page: String?) {
    val groups = frame.settings.list("groups")
    val group = groups.firstOrNull { it.text("name") == page }
    // The page Models has its own column: it waits for its data first.
    if (page == MODELS_PAGE) {
        ModelsPage(frame)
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
    Pending(frame)
    SmallTitle(texts["sec_behavior"])
    PageCard {
        // The models of each use: its own page, as the first row.
        ArrowRow(title = texts["models_row"], onClick = { frame.open(MODELS_PAGE) })
        for (group in groups) {
            val settings = group.list("settings")
            val changed = settings.count { it.flag("overridden") }
            // The number of settings with a value that is not the start value, when there is one.
            ArrowRow(
                title = group.text("title"),
                actions = if (changed > 0) ({ Value(changed.toString()) }) else null,
                onClick = { frame.open(group.text("name")) },
            )
        }
    }
    SmallTitle(texts["sec_application"])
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
    SmallTitle(texts["sec_information"])
    PageCard {
        ArrowRow(title = texts["row_about"], onClick = { frame.open(ABOUT_PAGE) })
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
        TextButton(text = frame.texts["restart"], onClick = { askRestart(frame) }, modifier = Modifier.padding(16.dp))
    }
}

private fun askRestart(frame: Frame) {
    frame.ask(frame.texts["restart_ask"], frame.texts["restart"]) {
        call("POST", "/api/restart") { answer -> frame.tell(if (answer.status == 200) frame.texts["restarting"] else "(${answer.status})") }
    }
}

@Composable
private fun GroupPage(frame: Frame, group: JsonElement) {
    PageCard {
        for (setting in group.list("settings")) SettingRow(frame, setting)
    }
}

private fun send(frame: Frame, key: String, body: String) {
    call("POST", "/api/settings/$key", body) { answer ->
        frame.tell(
            when {
                answer.status == 200 && answer.body.flag("waits") -> frame.texts["stored_for_restart"]
                else -> result(frame.texts, answer)
            },
        )
        frame.reload()
    }
}

fun result(texts: Texts, answer: Answer): String = when (answer.status) {
    200 -> texts["changed"]
    400, 422 -> texts["refused"]
    else -> "(${answer.status})"
}

@Composable
private fun SettingRow(frame: Frame, setting: JsonElement) {
    val texts = frame.texts
    val key = setting.text("key")
    val kind = setting.text("kind")
    // The note of the row, behind its (i) button: what the setting does, and a restart that it needs. The
    // limits of a number are in its dialog.
    val note = listOf(setting.text("about"), if (setting.flag("live")) "" else texts["needs_restart"]).filter { it.isNotEmpty() }.joinToString("\n")
    // A model setting that has no effect now (the page Models gives the order): this stays on the page.
    val state = setting.text("replaced_by").let { if (it.isEmpty()) null else texts.fill("replaced", "by" to it) }
    val changed = setting.flag("overridden")
    val reset = { send(frame, key, """{"reset": true}""") }
    val resetAction: (@Composable RowScope.() -> Unit)? = if (changed) ({ IconAction(MiuixIcons.Symbol.Reset, onClick = reset) }) else null
    when (kind) {
        "bool" -> SwitchRow(
            title = setting.text("name"), checked = setting.text("stored") == "true", note = note, state = state, actions = resetAction,
        ) { on -> send(frame, key, buildJsonObject { put("value", on) }.toString()) }
        "choice" -> {
            // A value that is not the start value: the list has the start value as its last entry.
            val choices = setting.list("choices").map { (it as? JsonPrimitive)?.content ?: "" }
            // The words of the values, in the same order: the row shows these and posts the value.
            val labels = setting.list("labels").map { plain((it as? JsonPrimitive)?.content ?: "") }
            ChoiceRow(
                title = setting.text("name"),
                items = if (changed) labels + texts["start_value"] else labels,
                selected = choices.indexOfFirst { it.equals(setting.text("stored"), ignoreCase = true) }.coerceAtLeast(0),
                note = note, state = state,
            ) { index ->
                if (index < choices.size) send(frame, key, buildJsonObject { put("value", choices[index]) }.toString()) else reset()
            }
        }
        "int", "float" -> NumberRow(
            frame = frame,
            title = setting.text("name"),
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
        "topics" -> {
            HeadRow(title = setting.text("name"), note = note, state = state, actions = resetAction)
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
