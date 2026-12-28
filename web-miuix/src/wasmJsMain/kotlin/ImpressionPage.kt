// Her impression of each member of a chat, for the owner: the page behind the row "Her impressions" of the page
// of a chat. GET /api/chats/<ID>/impressions; the members who write most come first.
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import kotlinx.serialization.json.JsonElement
import top.yukonga.miuix.kmp.basic.BasicComponent

/** The end of the page name of her impressions in a chat: "<ID>/impressions". */
const val IMPRESSIONS = "/impressions"

@Composable
fun ImpressionPage(frame: Frame, chat: String) {
    var found by remember { mutableStateOf<JsonElement?>(null) }
    var problem by remember { mutableStateOf<Int?>(null) }
    var loads by remember { mutableStateOf(0) }
    PageTitle(frame, frame.texts["chat_impressions"])
    LaunchedEffect(loads) {
        call("GET", "/api/chats/$chat$IMPRESSIONS") { answer ->
            if (answer.status == 200) found = answer.body else problem = answer.status
        }
    }
    val page = found
    if (page == null) {
        Waiting(problem) { problem = null; loads += 1 }
        return
    }
    val members = page.list("impressions")
    PageColumn {
        PageCard {
            if (members.isEmpty()) BasicComponent(title = frame.texts["none"])
            for (member in members) BasicComponent(title = plain(member.text("name")), summary = plain(member.text("text")))
        }
    }
}
