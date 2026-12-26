// The memories of a chat, newest first, with a search field: the page behind the row "Memories" of the page
// of a chat. GET /api/chats/<ID>/memories?q=<text>&limit=<n>; the sign of a row is DELETE .../memories/<number>.
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.delay
import kotlinx.serialization.json.JsonElement
import top.yukonga.miuix.kmp.basic.BasicComponent
import top.yukonga.miuix.kmp.basic.Text
import top.yukonga.miuix.kmp.basic.TextButton
import top.yukonga.miuix.kmp.basic.TextField
import top.yukonga.miuix.kmp.icon.MiuixIcons
import top.yukonga.miuix.kmp.icon.symbol.Close1
import top.yukonga.miuix.kmp.theme.MiuixTheme

/** The end of the page name of the memories of a chat: "<ID>/memories". */
const val MEMORIES = "/memories"

/** The rows of the first answer, and how many more a tap on "More" asks for. */
private const val STEP = 50

/** The text for a query of an address: each byte as %XX. */
private fun escaped(text: String): String =
    text.encodeToByteArray().joinToString("") { byte -> "%" + (byte.toInt() and 0xFF).toString(16).padStart(2, '0') }

/** At most the first 100 characters, and no half of an emoji at the end. */
private fun start(text: String): String = text.take(100).trimEnd { it.isHighSurrogate() }

@Composable
fun MemoryPage(frame: Frame, chat: String) {
    val texts = frame.texts
    var query by remember { mutableStateOf("") }
    var limit by remember { mutableStateOf(STEP) }
    var loads by remember { mutableStateOf(0) }
    var found by remember { mutableStateOf<JsonElement?>(null) }
    var problem by remember { mutableStateOf<Int?>(null) }
    val path = "/api/chats/$chat$MEMORIES"
    // The server searches for at most 100 characters, and a longer line of a request is refused.
    val address = "$path?limit=$limit&q=${escaped(start(query.trim()))}"
    val wanted by rememberUpdatedState(address to loads)
    val name = texts["chat_memories"]
    LaunchedEffect(name) { frame.name(name) }
    LaunchedEffect(address, loads) {
        // A letter that follows in 300 ms starts the wait again: one request for a typed word.
        if (found != null) delay(300)
        val asked = address to loads
        call("GET", address) { answer ->
            // An answer for the text of before, or from before a delete, does not take the place of a newer one.
            if (asked == wanted) {
                if (answer.status == 200) found = answer.body
                else if (found == null) problem = answer.status
                else frame.tell(result(texts, answer))
            }
        }
    }
    val page = found
    if (page == null) {
        Waiting(problem) { problem = null; loads += 1 }
        return
    }
    PageColumn {
        TextField(
            value = query, onValueChange = { query = it; limit = STEP }, label = texts["memory_search"], useLabelAsPlaceholder = true,
            singleLine = true, modifier = Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 6.dp),
        )
        val rows = page.list("memories")
        if (rows.isNotEmpty()) PageCard {
            for (row in rows) {
                BasicComponent(endActions = {
                    IconAction(MiuixIcons.Symbol.Close1) {
                        val asked = texts.fill("memory_delete_ask", "text" to plain(row.text("text")).let { if (it.length > 100) start(it) + "…" else it })
                        frame.ask(Question(asked, texts["memory_delete"], destroys = true) {
                            call("DELETE", "$path/${row.long("id")}") { answer ->
                                // 404: a newer wording took the place of the row; the reload shows it.
                                frame.tell(when (answer.status) {
                                    200 -> texts["memory_deleted"]
                                    404 -> texts["not_changed"]
                                    else -> result(texts, answer)
                                })
                                loads += 1
                            }
                        })
                    }
                }) {
                    Text(plain(row.text("text")))
                    Text(row.text("day"), color = MiuixTheme.colorScheme.onSurfaceVariantSummary, fontSize = MiuixTheme.textStyles.body2.fontSize)
                }
            }
        }
        if (page.long("total") > rows.size && rows.size < page.long("max")) {
            TextButton(
                text = texts["more"], onClick = { limit += STEP },
                modifier = Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 6.dp),
            )
        }
    }
}
