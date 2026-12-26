// The page Activity of the tab Discover: her newest turns (replies, joins, her own messages,
// follow-ups) and why each one ended. GET /api/turns gives the list, newest first; a tap on a row opens a
// sheet with the steps of that turn (GET /api/turns/<ID>). The names of the chats come from GET /api/chats.
// IDs, times, counts and the names of the rules only: the API has no chat text.
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.DpSize
import androidx.compose.ui.unit.dp
import kotlinx.serialization.json.JsonElement
import top.yukonga.miuix.kmp.basic.BasicComponent
import top.yukonga.miuix.kmp.basic.SmallTitle
import top.yukonga.miuix.kmp.basic.Text
import top.yukonga.miuix.kmp.basic.TextButton
import top.yukonga.miuix.kmp.glass.GlassBottomSheet
import top.yukonga.miuix.kmp.glass.GlassCard
import top.yukonga.miuix.kmp.theme.MiuixTheme

/** The name of the page in the frame (no group of the settings table has this name). */
const val ACTIVITY_PAGE = "activity"

/** The turns that the page shows first, and how many more a tap on "More" shows. */
private const val TURNS_STEP = 50

@Composable
fun ActivityPage(frame: Frame) {
    val texts = frame.texts
    var turns by remember { mutableStateOf<JsonElement?>(null) }
    var problem by remember { mutableStateOf<Int?>(null) }
    var chats by remember { mutableStateOf<JsonElement?>(null) }
    var open by remember { mutableStateOf<JsonElement?>(null) }
    var shown by remember { mutableStateOf(false) }
    var count by remember { mutableStateOf(TURNS_STEP) }
    LaunchedEffect(Unit) {
        call("GET", "/api/turns") { answer -> if (answer.status == 200) turns = answer.body else problem = answer.status }
        // The names only: with no answer, a row shows the chat ID.
        call("GET", "/api/chats") { answer -> if (answer.status == 200) chats = answer.body }
    }
    val all = turns
    if (all == null) {
        Waiting(problem)
        return
    }
    val names = chats.list("chats").associate { it.long("id") to chatName(texts, it) }
    val rows = all.list("turns")
    PageColumn {
        if (rows.isEmpty()) PageCard { Text(texts["none"], Modifier.padding(16.dp)) }
        else PageCard {
            for (turn in rows.take(count)) {
                val chat = turn.long("chat")
                ArrowRow(
                    title = names[chat] ?: chat.toString(),
                    state = clockShort(texts.language, turn.number("started")) + "\n" + kindName(texts, turn.text("kind")),
                    actions = { OutcomeValue(texts, turn, lasted(turn.number("ms"))) },
                    onClick = {
                        call("GET", "/api/turns/${turn.text("id")}") { answer ->
                            if (answer.status == 200) {
                                open = answer.body
                                shown = true
                            } else {
                                frame.tell("(${answer.status})")
                            }
                        }
                    },
                )
            }
        }
        if (rows.size > count) {
            TextButton(
                text = texts["more"], onClick = { count += TURNS_STEP },
                modifier = Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 6.dp),
            )
        }
    }
    val one = open
    val title = if (one == null) "" else (names[one.long("chat")] ?: one.long("chat").toString())
    GlassBottomSheet(
        onDismissRequest = { shown = false }, show = shown, backdrop = LocalBackdrop.current, title = title,
        insideMargin = DpSize(12.dp, 0.dp),
    ) { padding ->
        if (one != null) TurnSheet(texts, one, Modifier.padding(padding))
    }
}

/** The steps of one turn: the facts of the turn, then one row for each step: its rule and, under it, its stage;
 * at the right the verdict and the ms since the start of the turn. */
@Composable
private fun TurnSheet(texts: Texts, turn: JsonElement, modifier: Modifier) {
    Column(modifier.fillMaxWidth().heightIn(max = 600.dp).verticalScroll(rememberScrollState()).padding(bottom = 24.dp)) {
        GlassCard(Modifier.fillMaxWidth(), insideMargin = PaddingValues(0.dp)) {
            BasicComponent(
                title = kindName(texts, turn.text("kind")),
                summary = clockShort(texts.language, turn.number("started")),
                endActions = { OutcomeValue(texts, turn, "") },
            )
            if (turn.text("model").isNotEmpty()) ValueRow(texts["activity_model"], turn.text("model"))
            if (turn.number("bubbles") > 0) ValueRow(texts["activity_bubbles"], whole(turn.number("bubbles")))
            val took = lasted(turn.number("ms"))
            if (took.isNotEmpty()) ValueRow(texts["activity_took"], took)
        }
        SmallTitle(texts["activity_steps"], insideMargin = PaddingValues(start = 16.dp, top = 12.dp, end = 0.dp, bottom = 8.dp))
        GlassCard(Modifier.fillMaxWidth(), insideMargin = PaddingValues(0.dp)) {
            // A `drop` is not an error (a pass of hers is one), so the steps have no error color.
            for (step in turn.list("steps")) {
                val rule = step.text("rule")
                BasicComponent(
                    title = rule.ifEmpty { step.text("stage") },
                    summary = if (rule.isEmpty()) null else step.text("stage"),
                    endActions = {
                        Column(horizontalAlignment = Alignment.End) {
                            Value(step.text("verdict"))
                            if (step.number("ms") > 0) Value("+" + whole(step.number("ms")) + " ms")
                        }
                    },
                )
            }
            val more = turn.number("more_steps")
            if (more > 0) ValueRow("…", "+" + whole(more))
        }
    }
}

/** The outcome as one short word (the error color for a failed turn), and `extra` after it. */
@Composable
private fun OutcomeValue(texts: Texts, turn: JsonElement, extra: String) {
    val outcome = turn.text("outcome")
    Column(horizontalAlignment = Alignment.End) {
        Text(
            outcomeName(texts, outcome),
            color = if (outcome == "failed") MiuixTheme.colorScheme.error else MiuixTheme.colorScheme.onSurfaceVariantActions,
            fontSize = MiuixTheme.textStyles.body2.fontSize, textAlign = TextAlign.End,
        )
        if (extra.isNotEmpty()) Value(extra)
    }
}

private fun outcomeName(texts: Texts, outcome: String): String = when (outcome) {
    "sent" -> texts["own_sent"]
    "passed" -> texts["activity_passed"]
    "dropped" -> texts["own_dropped"]
    "failed" -> texts["own_failed"]
    "waited" -> texts["activity_waited"]
    else -> texts["activity_unknown"]
}

private fun kindName(texts: Texts, kind: String): String = when (kind) {
    "reply", "join", "own", "follow_up" -> texts["activity_$kind"]
    else -> kind
}

/** How long a turn took, in seconds; "" when it rounds to 0.0 s. */
private fun lasted(ms: Double): String = if (ms >= 100) seconds(ms) + " s" else ""

@JsFun("(language, seconds) => new Date(seconds * 1000).toLocaleTimeString(language, {hour: '2-digit', minute: '2-digit'})")
private external fun clockShortOf(language: String, seconds: Double): String

fun clockShort(language: String, seconds: Double): String = if (seconds > 0) clockShortOf(language, seconds) else "—"
