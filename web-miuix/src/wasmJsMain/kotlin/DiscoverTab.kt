// The tab Discover: the model use of today, by model and by kind, her own
// messages, and the newest failed attempts. Counts and model names only (GET /api/discover). Its first row
// opens the page Activity (ActivityPage.kt).
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import kotlinx.serialization.json.JsonElement
import top.yukonga.miuix.kmp.basic.SmallTitle

@Composable
fun DiscoverTab(frame: Frame, page: String?) {
    if (page == ACTIVITY_PAGE) {
        ActivityPage(frame)
        return
    }
    if (page == ROOM_PAGE) {
        RoomPage()
        return
    }
    val texts = frame.texts
    var facts by remember { mutableStateOf<JsonElement?>(null) }
    var problem by remember { mutableStateOf<Int?>(null) }
    var loads by remember { mutableStateOf(0) }
    LaunchedEffect(loads) {
        call("GET", "/api/discover") { answer -> if (answer.status == 200) facts = answer.body else problem = answer.status }
    }
    val now = facts
    if (now == null) {
        Waiting(problem) { problem = null; loads += 1 }
        return
    }
    val total = now.obj("total")
    PageColumn {
        PageCard {
            ArrowRow(title = texts["activity"], onClick = { frame.open(ACTIVITY_PAGE) })
            if (now.flag("room")) ArrowRow(title = texts["room"], onClick = { frame.open(ROOM_PAGE) })
        }
        // A count of 0 has no row, and a card with no row is not there.
        val today = buildList {
            // A request has an attempt at each model that it went to: the attempts have a row when they are more.
            val retried = total.number("attempts") > total.number("requests")
            for ((label, key) in listOf("today_requests" to "requests", "today_attempts" to "attempts", "today_failed" to "failed",
                "today_tokens" to "output_tokens")) {
                if (total.number(key) > 0 && (key != "attempts" || retried)) add(texts[label] to whole(total.number(key)))
            }
            if (total.text("cost") != "0") add(texts["today_cost"] to total.text("cost"))
        }
        Counts(texts["today"], today)
        // A model counts its attempts (a request that went to a second model is at each), a kind its requests.
        for ((title, number, name) in listOf(Triple("by_model", "attempts", "model"), Triple("by_kind", "requests", "label"))) {
            val count = if (number == "attempts") "count_attempts" else "count_requests"
            val rows = now.list(title)
            if (rows.isEmpty()) continue
            SmallTitle(texts[title])
            PageCard {
                for (row in rows) {
                    FactRow(
                        title = row.text(name).ifEmpty { "—" },
                        summary = if (row.number("mean_ms") >= 100) texts.fill("mean_time", "n" to seconds(row.number("mean_ms"))) else null,
                        value = texts.fill(count, "n" to whole(row.number(number))),
                        under = if (row.number("failed") > 0) texts.fill("count_failed", "n" to whole(row.number("failed"))) else null,
                        alert = 2,
                    )
                }
            }
        }
        val own = now.obj("own_messages")
        val outcomes = listOf("own_sent" to "sent", "own_passed" to "passed", "own_dropped" to "dropped", "own_failed" to "failed")
        Counts(texts["own_messages"], outcomes.filter { own.number(it.second) > 0 }.map { texts[it.first] to whole(own.number(it.second)) })
        // No failed attempt: no card.
        val failures = now.list("failures")
        if (failures.isNotEmpty()) SmallTitle(texts["failures"])
        if (failures.isNotEmpty()) PageCard {
            for (item in failures) {
                val attempt = item.number("attempt")
                FactRow(
                    title = item.text("model").ifEmpty { "—" }, summary = item.text("kind"),
                    value = item.text("time"), under = if (attempt > 1) texts.fill("attempt_number", "n" to whole(attempt)) else null,
                )
            }
        }
    }
}

/** A title and a card with one row for each name and its value; nothing when there is no row. */
@Composable
private fun Counts(title: String, rows: List<Pair<String, String>>) {
    if (rows.isEmpty()) return
    SmallTitle(title)
    PageCard { for ((label, value) in rows) ValueRow(label, value) }
}

fun whole(value: Double): String = value.toLong().toString()

fun seconds(ms: Double): String {
    val tenths = (ms / 100.0).toLong()
    return "${tenths / 10}.${tenths % 10}"
}
