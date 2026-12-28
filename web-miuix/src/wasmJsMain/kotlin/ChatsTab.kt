// The tab Chats: the allowed groups and the private chat of the owner, with a
// search field; the page of a chat has its tone, pacing, her own messages, its language, her feelings and
// its counts; the row of the memories opens MemoryPage.kt. The name of the chat is the title of the top bar. GET /api/chats, GET /api/chats/<ID>; a change is POST /api/chats/<ID> with one key.
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import top.yukonga.miuix.kmp.basic.BasicComponent
import top.yukonga.miuix.kmp.basic.SmallTitle
import top.yukonga.miuix.kmp.basic.TextButton
import top.yukonga.miuix.kmp.basic.TextField
import top.yukonga.miuix.kmp.icon.MiuixIcons
import top.yukonga.miuix.kmp.icon.symbol.Reset

/** The page of the tab Chats: the ID of the open chat as text (a page name of the frame), the ID with MEMORIES
 * for its memories or with IMPRESSIONS for her impressions, or null. */
@Composable
fun ChatsTab(frame: Frame, page: String?) {
    if (page != null && page.endsWith(MEMORIES)) {
        MemoryPage(frame, page.removeSuffix(MEMORIES))
        return
    }
    if (page != null && page.endsWith(IMPRESSIONS)) {
        ImpressionPage(frame, page.removeSuffix(IMPRESSIONS))
        return
    }
    var chats by remember { mutableStateOf<JsonElement?>(null) }
    var problem by remember { mutableStateOf<Int?>(null) }
    var loads by remember { mutableStateOf(0) }
    LaunchedEffect(loads) {
        call("GET", "/api/chats") { answer ->
            when {
                answer.status == 200 -> chats = answer.body
                chats == null -> problem = answer.status
                else -> frame.tell(failure(answer.status))
            }
        }
    }
    val all = chats
    if (all == null) {
        Waiting(problem) { problem = null; loads += 1 }
        return
    }
    val chat = all.list("chats").firstOrNull { page != null && it.long("id").toString() == page }
    val reload = { loads += 1 }
    // The page of a chat has its own column: it waits for the answer about the chat first.
    if (chat != null) ChatPage(frame, all, chat, reload) else PageColumn { ChatList(frame, all) }
}

fun chatName(texts: Texts, chat: JsonElement): String = when {
    chat.text("kind") == "private" -> texts["chat_private"]
    plain(chat.text("title")).isNotEmpty() -> plain(chat.text("title"))
    else -> texts.fill("chat_untitled", "id" to chat.long("id"))
}

private fun toneName(all: JsonElement?, tone: String): String = all.obj("tone_labels").text(tone).ifEmpty { tone }

private fun percent(value: Double): String = "${kotlin.math.round(value * 100).toLong()}%"

@Composable
private fun ChatList(frame: Frame, all: JsonElement) {
    val texts = frame.texts
    var query by remember { mutableStateOf("") }
    TextField(
        value = query, onValueChange = { query = it }, label = texts["chats_search"], useLabelAsPlaceholder = true,
        modifier = Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 6.dp),
    )
    val wanted = query.trim().lowercase()
    val found = all.list("chats").filter { chat ->
        wanted.isEmpty() || (chatName(texts, chat) + " " + chat.long("id")).lowercase().contains(wanted)
    }
    // No chat for the typed text: no card.
    if (found.isNotEmpty()) PageCard {
        for (chat in found) {
            val tone = toneName(all, chat.text("tone"))
            ArrowRow(title = chatName(texts, chat), actions = { Value(tone) }, onClick = { frame.open(chat.long("id").toString()) })
        }
    }
}

@Composable
private fun ChatPage(frame: Frame, all: JsonElement, chat: JsonElement, reload: () -> Unit) {
    val texts = frame.texts
    val id = chat.long("id")
    var detail by remember(id) { mutableStateOf<JsonElement?>(null) }
    var detailLoads by remember(id) { mutableStateOf(0) }
    var problem by remember(id) { mutableStateOf<Int?>(null) }
    LaunchedEffect(id, detailLoads) {
        call("GET", "/api/chats/$id") { answer ->
            when {
                answer.status == 200 -> detail = answer.body
                detail == null -> problem = answer.status
                else -> frame.tell(failure(answer.status))
            }
        }
    }
    fun send(body: String) {
        call("POST", "/api/chats/$id", body) { answer ->
            frame.tell(if (answer.status == 200) texts["chat_changed"] else result(texts, answer))
            reload()
            detailLoads += 1
        }
    }
    val name = chatName(texts, chat)
    PageTitle(frame, name)
    PageColumn {
        // The settings come with the list of chats: they stay when the request for the counts fails.
        ChatSettings(frame, all, chat) { body -> send(body) }
        val now = detail
        if (now != null) ChatFacts(frame, id, now) { body -> send(body) } else problem?.let { Problem(it) { problem = null; detailLoads += 1 } }
    }
}

/** The card of the settings of a chat: its tone, pacing, her own messages and its language. */
@Composable
private fun ChatSettings(frame: Frame, all: JsonElement, chat: JsonElement, send: (String) -> Unit) {
    val texts = frame.texts
    PageCard {
        val tones = listOf("default") + all.list("tones").map { (it as? JsonPrimitive)?.content ?: "" }
        ChoiceRow(
            title = texts["chat_tone"],
            items = tones.map { if (it == "default") texts["default"] + " (" + toneName(all, all.text("default_tone")) + ")" else toneName(all, it) },
            selected = if (chat.flag("tone_default")) 0 else tones.indexOf(chat.text("tone")).coerceAtLeast(0),
            note = texts["chat_tone_about"],
        ) { index -> send(buildJsonObject { put("tone", tones[index]) }.toString()) }
        if (chat.text("kind") != "private") PacingRow(frame, all, chat) { body -> send(body) }
        // Her own messages are off for the bot, or this chat is not in their list: a switch that cannot move.
        // The cause stays on the page, because it decides if the switch can move.
        val proactive = chat.text("proactive")
        val can = proactive == "on" || proactive == "paused"
        SwitchRow(
            title = texts["chat_proactive"],
            checked = proactive == "on",
            note = texts["chat_proactive_about"],
            state = when {
                can -> null
                proactive == "disabled" -> texts["chat_proactive_disabled"]
                else -> texts["chat_proactive_not_configured"]
            },
            enabled = can,
        ) { on -> send(buildJsonObject { put("proactive_paused", !on) }.toString()) }
        val codes = listOf("default") + all.list("languages").map { (it as? JsonPrimitive)?.content ?: "" }
        ChoiceRow(
            title = texts["chat_language"],
            items = codes.map { if (it == "default") texts["default"] else plain(all.obj("language_labels").text(it)).ifEmpty { it } },
            selected = codes.indexOf(chat.text("language").ifEmpty { "default" }).coerceAtLeast(0),
            note = texts["chat_language_about"],
        ) { index -> send(buildJsonObject { put("language", codes[index]) }.toString()) }
    }
}

/** Her feelings in a chat and the counts of the chat (`now`, the answer of GET /api/chats/<ID>). */
@Composable
private fun ChatFacts(frame: Frame, id: Long, now: JsonElement, send: (String) -> Unit) {
    val texts = frame.texts
    // No feeling and no cool member: no card.
    val events = now.list("events")
    if (events.isNotEmpty()) SmallTitle(texts["chat_feelings"])
    if (events.isNotEmpty()) PageCard {
        for (event in events) {
            val delta = event.long("delta")
            FactRow(
                title = plain(event.text("name")), summary = texts["felt_" + event.text("felt")],
                value = if (delta > 0) "+$delta" else "$delta", under = event.text("ago"),
            )
        }
    }
    val cool = now.list("cool")
    if (cool.isNotEmpty()) SmallTitle(texts["chat_cool"])
    if (cool.isNotEmpty()) PageCard {
        for (member in cool) {
            BasicComponent(
                title = plain(member.text("name")),
                summary = texts.fill("chat_affinity", "n" to member.long("affinity")),
                insideMargin = PaddingValues(horizontal = 16.dp, vertical = 8.dp),
                endActions = {
                    TextButton(text = texts["chat_reset_feeling"], onClick = {
                        val asked = texts.fill("chat_reset_ask", "name" to plain(member.text("name")))
                        frame.ask(Question(asked, texts["chat_reset_feeling"], destroys = true) {
                            send(buildJsonObject { put("reset_feeling", member.long("user_id")) }.toString())
                        })
                    })
                },
            )
        }
    }
    SmallTitle(texts["chat_counts"])
    PageCard {
        val counts = now.obj("counts")
        ArrowRow(title = texts["chat_memories"], actions = { Value(counts.long("memories_live").toString()) }, onClick = { frame.open("$id$MEMORIES") })
        if (counts.long("impressions") > 0) {
            ArrowRow(title = texts["chat_impressions"], actions = { Value(counts.long("impressions").toString()) }, onClick = { frame.open("$id$IMPRESSIONS") })
        }
        // A count of 0 has no row. The row of the memories stays: it opens their page.
        for ((label, key) in listOf("chat_messages" to "messages", "chat_stickers" to "stickers_sent",
            "chat_stickers_answered" to "stickers_reacted", "chat_reactions_today" to "reactions")) {
            if (counts.long(key) > 0) ValueRow(texts[label], counts.long(key).toString())
        }
    }
}

@Composable
private fun PacingRow(frame: Frame, all: JsonElement, chat: JsonElement, send: (String) -> Unit) {
    val texts = frame.texts
    NumberRow(
        frame = frame,
        title = texts["chat_pacing"],
        stored = kotlin.math.round(chat.number("pacing") * 100).toLong().toString(),
        decimal = true,
        note = texts["chat_pacing_about"],
        limits = texts["default"] + ": " + percent(all.number("default_pacing")),
        unit = "%",
        // A pacing of this chat: the sign puts the default back.
        actions = { if (!chat.flag("pacing_default")) IconAction(MiuixIcons.Symbol.Reset) { send("""{"pacing": "default"}""") } },
    ) { typed ->
        // A number from 0 to 100, rounded to a whole percent.
        val number = typed.trim().toDoubleOrNull()
        if (number == null || number.isNaN() || number < 0.0 || number > 100.0) {
            frame.tell(texts["refused"])
        } else {
            send(buildJsonObject { put("pacing", kotlin.math.round(number) / 100.0) }.toString())
        }
    }
}
