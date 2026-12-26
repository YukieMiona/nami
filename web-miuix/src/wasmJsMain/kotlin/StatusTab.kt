// The tab Status: the start time, the commit, the models, the features.
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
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
import top.yukonga.miuix.kmp.basic.SmallTitle
import top.yukonga.miuix.kmp.basic.Text

@OptIn(ExperimentalLayoutApi::class)
@Composable
fun StatusTab(texts: Texts) {
    var status by remember { mutableStateOf<JsonElement?>(null) }
    var problem by remember { mutableStateOf<Int?>(null) }
    var loads by remember { mutableStateOf(0) }
    LaunchedEffect(loads) {
        call("GET", "/api/status") { answer -> if (answer.status == 200) status = answer.body else problem = answer.status }
    }
    val now = status
    if (now == null) {
        Waiting(problem) { problem = null; loads += 1 }
        return
    }
    val models = now.obj("models")
    PageColumn {
        PageCard {
            ValueRow(texts["status_since"], clock(texts.language, now.long("started_at")))
            if (now.text("revision").isNotEmpty()) ValueRow(texts["status_revision"], now.text("revision"))
        }
        SmallTitle(texts["status_models"])
        PageCard {
            ValueRow(texts["status_writer"], models.text("writer").ifEmpty { texts["none"] })
            if (models.text("second").isNotEmpty()) ValueRow(texts["status_second"], models.text("second"))
            if (models.text("backup").isNotEmpty()) ValueRow(texts["status_backup"], models.text("backup"))
            if (models.text("primary_in_cooldown").isNotEmpty()) ValueRow(texts["status_cooldown"], models.text("primary_in_cooldown"))
        }
        val names = now.list("features_on").map { it.text("name") }
        if (names.isNotEmpty()) {
            SmallTitle(texts["status_features_on"])
            // One text for each feature: a line breaks only between two features (a name that
            // was cut in two, and a "·" at the start of a line, were seen on a phone, 2026-11-21).
            PageCard {
                FlowRow(
                    Modifier.padding(16.dp),
                    horizontalArrangement = Arrangement.spacedBy(16.dp),
                    verticalArrangement = Arrangement.spacedBy(8.dp),
                ) {
                    // FlowRow gives each item the width of a whole line: a name that fits on a line stays in one piece,
                    // and only a name wider than the card wraps inside itself.
                    for (name in names) Text(name)
                }
            }
        }
    }
}

@JsFun("(language, seconds) => new Date(seconds * 1000).toLocaleString(language, {year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit'})")
private external fun clockOf(language: String, seconds: Double): String

/** The date and the time of the day, in the language of the app and the time zone of the device. */
fun clock(language: String, seconds: Long): String = if (seconds > 0) clockOf(language, seconds.toDouble()) else "—"
