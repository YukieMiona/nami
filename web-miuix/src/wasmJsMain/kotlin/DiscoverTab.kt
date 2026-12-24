// The tab Discover: the model use of today, by model and by kind, her own
// messages, and the newest failed attempts. Counts and model names only (GET /api/discover). Its first row
// opens the page Activity (ActivityPage.kt).
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.padding
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import kotlinx.serialization.json.JsonElement
import top.yukonga.miuix.kmp.basic.BasicComponent
import top.yukonga.miuix.kmp.basic.SmallTitle
import top.yukonga.miuix.kmp.basic.Text

@Composable
fun DiscoverTab(frame: Frame, page: String?) {
    if (page == ACTIVITY_PAGE) {
        ActivityPage(frame)
        return
    }
    if (page == ROOM_PAGE) {
        RoomPage(frame)
        return
    }
    val texts = frame.texts
    var facts by remember { mutableStateOf<JsonElement?>(null) }
    var problem by remember { mutableStateOf(0) }
    LaunchedEffect(Unit) {
        call("GET", "/api/discover") { answer -> if (answer.status == 200) facts = answer.body else problem = answer.status }
    }
    if (problem != 0) {
        PageColumn { PageCard { Text("($problem)", Modifier.padding(16.dp)) } }
        return
    }
    val now = facts
    if (now == null) {
        Loading()
        return
    }
    val total = now.obj("total")
    PageColumn {
        PageCard {
            ArrowRow(title = texts["activity"], onClick = { frame.open(ACTIVITY_PAGE) })
            if (now.flag("room")) ArrowRow(title = texts["room"], onClick = { frame.open(ROOM_PAGE) })
        }
        SmallTitle(texts["today"])
        PageCard {
            ValueRow(texts["today_requests"], whole(total.number("requests")))
            ValueRow(texts["today_attempts"], whole(total.number("attempts")))
            ValueRow(texts["today_failed"], whole(total.number("failed")))
            ValueRow(texts["today_tokens"], whole(total.number("output_tokens")))
            ValueRow(texts["today_cost"], total.text("cost"))
        }
        for ((title, key, name) in listOf(Triple("by_model", "by_model", "model"), Triple("by_kind", "by_kind", "label"))) {
            val rows = now.list(key)
            if (rows.isEmpty()) continue
            SmallTitle(texts[title])
            PageCard {
                for (row in rows) {
                    val line = if (key == "by_model") {
                        texts.fill("model_line", "attempts" to whole(row.number("attempts")), "failed" to whole(row.number("failed")),
                            "mean" to seconds(row.number("mean_ms")))
                    } else {
                        texts.fill("use_line", "requests" to whole(row.number("requests")), "failed" to whole(row.number("failed")),
                            "mean" to seconds(row.number("mean_ms")))
                    }
                    BasicComponent(title = row.text(name).ifEmpty { "—" }, summary = line)
                }
            }
        }
        val own = now.obj("own_messages")
        SmallTitle(texts["own_messages"])
        PageCard {
            ValueRow(texts["own_sent"], whole(own.number("sent")))
            ValueRow(texts["own_passed"], whole(own.number("passed")))
            ValueRow(texts["own_dropped"], whole(own.number("dropped")))
            ValueRow(texts["own_failed"], whole(own.number("failed")))
        }
        // No failed attempt: no card (the count of today says 0).
        val failures = now.list("failures")
        if (failures.isNotEmpty()) SmallTitle(texts["failures"])
        if (failures.isNotEmpty()) PageCard {
            for (item in failures) {
                BasicComponent(
                    title = item.text("model").ifEmpty { "—" },
                    summary = texts.fill("failure_line", "kind" to item.text("kind"), "attempt" to whole(item.number("attempt"))) +
                        "  ·  " + item.text("time"),
                )
            }
        }
    }
}

fun whole(value: Double): String = value.toLong().toString()

fun seconds(ms: Double): String {
    val tenths = (ms / 100.0).toLong()
    return "${tenths / 10}.${tenths % 10}"
}
