// The rows that the pages share. A row has one line: its name at the left, and its value or its control at
// the right. A row with a note has an (i) button beside its name (Glass.kt); a state that
// decides if the row can change, or if a change has an effect, stays on the page as a second line.
//
// The scroll of a page and the dialog of a number follow the example app of miuix
// (https://github.com/compose-miuix-ui/miuix, tag v0.9.5-rc02, folder example/shared; Copyright 2025,
// compose-miuix-ui contributors, Apache-2.0). Each of them names its file of the example. The rows are the
// rows of miuix-preference and of miuix-glass 0.9.5-rc02 (SwitchPreference.kt, ArrowPreference.kt,
// GlassDropdownPreference.kt; the same license) with a slot for the title in place of a text.
import androidx.compose.animation.EnterTransition
import androidx.compose.animation.ExitTransition
import androidx.compose.foundation.Image
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.RowScope
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.compositionLocalOf
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.rotate
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.geometry.Rect
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.ColorFilter
import androidx.compose.ui.input.nestedscroll.nestedScroll
import androidx.compose.ui.layout.boundsInWindow
import androidx.compose.ui.layout.onGloballyPositioned
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.text.TextRange
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.TextFieldValue
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import top.yukonga.miuix.kmp.basic.BasicComponent
import top.yukonga.miuix.kmp.basic.Card
import top.yukonga.miuix.kmp.basic.DropdownArrowEndAction
import top.yukonga.miuix.kmp.basic.Icon
import top.yukonga.miuix.kmp.basic.IconButton
import top.yukonga.miuix.kmp.basic.InfiniteProgressIndicator
import top.yukonga.miuix.kmp.basic.ScrollBehavior
import top.yukonga.miuix.kmp.basic.SmallTitle
import top.yukonga.miuix.kmp.basic.Switch
import top.yukonga.miuix.kmp.basic.Text
import top.yukonga.miuix.kmp.basic.TextButton
import top.yukonga.miuix.kmp.basic.TextField
import top.yukonga.miuix.kmp.glass.GlassDropdownPopup
import top.yukonga.miuix.kmp.glass.GlassPopupItem
import top.yukonga.miuix.kmp.glass.glassPopupAnchorValue
import top.yukonga.miuix.kmp.glass.rememberGlassPopupAnchor
import top.yukonga.miuix.kmp.icon.MiuixIcons
import androidx.compose.foundation.layout.wrapContentSize
import top.yukonga.miuix.kmp.squircle.squircleBackground
import top.yukonga.miuix.kmp.symbol.VariableSymbol
import top.yukonga.miuix.kmp.symbol.SymbolWeights
import top.yukonga.miuix.kmp.symbol.rememberSymbolPainter
import top.yukonga.miuix.kmp.icon.symbol.Next
import top.yukonga.miuix.kmp.theme.MiuixTheme
import top.yukonga.miuix.kmp.utils.MiuixPopupUtils.Companion.PopupLayout
import top.yukonga.miuix.kmp.utils.overScrollVertical

/** The heights of the top bar and of the tab bar (the frame gives them). */
val LocalPagePadding = compositionLocalOf { PaddingValues(0.dp) }

/** The scroll behavior of the top bar of the frame: the big title collapses when a page scrolls. */
val LocalPageScroll = compositionLocalOf<ScrollBehavior?> { null }

/** The column of a page: it scrolls under the two bars of the frame, with the spring of miuix past its two
 * ends, and it moves the big title of the top bar. The order of the modifiers is that of the miuix example
 * (utils/PageUtils.kt, `pageScrollModifiers`), which does it for a LazyColumn with a content padding. */
@Composable
fun PageColumn(content: @Composable ColumnScope.() -> Unit) {
    val bar = LocalPageScroll.current
    val onOffset: ((Float) -> Unit)? = remember(bar) { bar?.let { behavior -> { offset: Float -> behavior.state.overscrollOffset = offset } } }
    Column(
        Modifier.fillMaxSize()
            .overScrollVertical(onOffsetChanged = onOffset)
            .then(if (bar != null) Modifier.nestedScroll(bar.nestedScrollConnection) else Modifier)
            .verticalScroll(rememberScrollState(), overscrollEffect = null)
            .padding(LocalPagePadding.current).padding(bottom = 16.dp),
        content = content,
    )
}

/** A card of a page: the full width with a margin of 12 dp at the sides. Each card of the app is one of these,
 * so a card with a short text is as wide as the others (a narrow card was seen on a phone, 2026-11-21). */
@Composable
fun PageCard(content: @Composable ColumnScope.() -> Unit) {
    Card(Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 6.dp), content = content)
}

/** The small title over a card, with the (i) button of the note of the card beside it, and `action` after it
 * (a control of the whole card). */
@Composable
fun NotedTitle(title: String, note: String, action: (@Composable () -> Unit)? = null) {
    Row(verticalAlignment = Alignment.CenterVertically) {
        SmallTitle(title, insideMargin = PaddingValues(start = 28.dp, top = 8.dp, end = 0.dp, bottom = 8.dp))
        InfoButton(title, note)
        action?.invoke()
    }
}

/** A sign beside the title of a card, in the size of the (i) button. */
@Composable
fun TitleAction(icon: VariableSymbol, onClick: () -> Unit) {
    IconButton(onClick = onClick, minWidth = 30.dp, minHeight = 28.dp) {
        Icon(painter = rememberSymbolPainter(icon), contentDescription = null, modifier = Modifier.size(18.dp), tint = MiuixTheme.colorScheme.onSurfaceVariantSummary)
    }
}

/** The value at the right of a row, in the color and the size that miuix gives the text beside an arrow. */
@Composable
fun Value(text: String, alert: Boolean = false) {
    Text(
        text, color = if (alert) MiuixTheme.colorScheme.error else MiuixTheme.colorScheme.onSurfaceVariantActions, fontSize = MiuixTheme.textStyles.body2.fontSize,
        textAlign = TextAlign.End,
    )
}

/** One row of a list of events: what it is at the left (a name, and one fact under it), and what came of it at the
 * right (the result, and one fact under it). `alert`: the line at the right that tells of a failure, in the error
 * color (1: the result, 2: the fact under it). With `onClick` the row has the arrow of ArrowRow. */
@Composable
fun FactRow(title: String, summary: String?, value: String, under: String? = null, alert: Int = 0, onClick: (() -> Unit)? = null) {
    val result: @Composable RowScope.() -> Unit = {
        Column(Modifier.align(Alignment.CenterVertically), horizontalAlignment = Alignment.End) {
            Value(value, alert == 1)
            if (!under.isNullOrEmpty()) Value(under, alert == 2)
        }
    }
    if (onClick == null) HeadRow(title, state = summary, actions = result) else ArrowRow(title, state = summary, actions = result, onClick = onClick)
}

/** The colors of the signs of IconRow, for the light and the dark theme (those of KeiHome, `Os4BadgePalette`). */
enum class Tint(val light: Long, val dark: Long) {
    Blue(0xFF0D5BD9, 0xFF56A8FF), Pink(0xFFB81D52, 0xFFF3749E), Gold(0xFFA86200, 0xFFDFBE66),
    Teal(0xFF0B6B65, 0xFF42D4CA), Purple(0xFF5B38C8, 0xFFA68BFF), Green(0xFF16743B, 0xFF5AD882),
}

/** A row that opens a page of the tab Settings: a sign in a square of its color, the name, and a value before the
 * arrow. The shape is that of `Os4NavigationRow` of KeiHome (Os4BadgeRow.kt, Apache-2.0). */
@Composable
fun IconRow(icon: VariableSymbol, tint: Tint, title: String, value: String = "", onClick: () -> Unit) {
    val dark = namiDark()
    val color = Color(if (dark) tint.dark else tint.light)
    ArrowRow(
        title = title, actions = if (value.isEmpty()) null else ({ Value(value) }), onClick = onClick,
        start = {
            Box(Modifier.size(36.dp).squircleBackground(color.copy(alpha = if (dark) 0.18f else 0.11f), 11.dp), contentAlignment = Alignment.Center) {
                Icon(painter = rememberSymbolPainter(icon), contentDescription = null, modifier = Modifier.size(19.dp), tint = color)
            }
        },
    )
}

/** One row with a name and a value at the right. */
@Composable
fun ValueRow(label: String, value: String) {
    BasicComponent(title = label, endActions = { Value(value) })
}

/** A control of a row that is a sign and has no text. `turn`: the sign is turned by this angle in degrees. */
@Composable
fun IconAction(icon: VariableSymbol, enabled: Boolean = true, turn: Float = 0f, onClick: () -> Unit) {
    IconButton(onClick = onClick, enabled = enabled) {
        Icon(painter = rememberSymbolPainter(icon), contentDescription = null, modifier = Modifier.rotate(turn), tint = MiuixTheme.colorScheme.onSurfaceVariantActions.copy(alpha = if (enabled) 1f else 0.3f))
    }
}

/** The padding of a row: with the (i) button of 28 dp, and without it, a row of one line is 56 dp high. */
private val RowMargin = PaddingValues(horizontal = 16.dp, vertical = 13.dp)

/** The second line of a row: a state that stays on the page. */
@Composable
private fun StateLine(state: String?, enabled: Boolean = true) {
    if (state.isNullOrEmpty()) return
    Text(
        state, fontSize = MiuixTheme.textStyles.body2.fontSize,
        color = if (enabled) MiuixTheme.colorScheme.onSurfaceVariantSummary else MiuixTheme.colorScheme.disabledOnSecondaryVariant,
    )
}

/** A row with a name and no control of its own (the head of a list of switches). */
@Composable
fun HeadRow(title: String, note: String? = null, state: String? = null, actions: (@Composable RowScope.() -> Unit)? = null) {
    BasicComponent(insideMargin = RowMargin, endActions = actions) {
        TitleLine(title, note)
        StateLine(state)
    }
}

/** A row with a switch. A tap on the row moves the switch; a tap on the (i) button does not. */
@Composable
fun SwitchRow(
    title: String,
    checked: Boolean,
    note: String? = null,
    state: String? = null,
    enabled: Boolean = true,
    actions: (@Composable RowScope.() -> Unit)? = null,
    onChange: (Boolean) -> Unit,
) {
    BasicComponent(
        insideMargin = RowMargin,
        onClick = { onChange(!checked) },
        role = Role.Switch,
        enabled = enabled,
        endActions = {
            if (actions != null) Row(Modifier.padding(end = 8.dp).align(Alignment.CenterVertically).weight(1f, fill = false)) { actions() }
            Switch(checked = checked, onCheckedChange = onChange, enabled = enabled)
        },
    ) {
        TitleLine(title, note, enabled)
        StateLine(state, enabled)
    }
}

/** A row with a choice: the chosen value at the right, and a tap opens a glass list from the value (the row
 * of miuix-glass, GlassDropdownPreference.kt, with the slot for the title). The list is in the popup host
 * of the Scaffold, and it leaves the host when its closing motion has ended. */
@Composable
fun ChoiceRow(
    title: String,
    items: List<String>,
    selected: Int,
    note: String? = null,
    state: String? = null,
    onSelect: (Int) -> Unit,
) {
    val backdrop = LocalBackdrop.current
    var open by remember { mutableStateOf(false) }
    val mounted = remember { mutableStateOf(false) }
    val anchor = rememberGlassPopupAnchor()
    var bounds by remember { mutableStateOf(Rect.Zero) }
    val enabled = items.isNotEmpty()
    val color = if (enabled) MiuixTheme.colorScheme.onSurfaceVariantActions else MiuixTheme.colorScheme.disabledOnSecondaryVariant
    BasicComponent(
        insideMargin = RowMargin,
        onClick = {
            mounted.value = true
            open = !open
        },
        role = Role.DropdownList,
        holdDownState = mounted.value,
        enabled = enabled,
        endActions = {
            Row(
                Modifier.onGloballyPositioned { bounds = it.boundsInWindow() }.glassPopupAnchorValue(anchor),
                verticalAlignment = Alignment.CenterVertically,
            ) {
                val value = items.getOrNull(selected)
                if (!value.isNullOrEmpty()) {
                    Text(
                        value, modifier = Modifier.padding(end = 8.dp).weight(1f, fill = false),
                        fontSize = MiuixTheme.textStyles.body2.fontSize, color = color, textAlign = TextAlign.End,
                    )
                }
                DropdownArrowEndAction(actionColor = color)
            }
        },
    ) {
        TitleLine(title, note, enabled)
        StateLine(state, enabled)
    }
    if (!mounted.value) return
    val isOpen by rememberUpdatedState(open)
    PopupLayout(
        visible = mounted, enableWindowDim = false, enableBackHandler = false,
        enterTransition = EnterTransition.None, exitTransition = ExitTransition.None,
    ) {
        Box(Modifier.fillMaxSize()) {
            GlassDropdownPopup(show = open, onDismissRequest = { open = false }, anchorBounds = bounds, backdrop = backdrop, anchor = anchor) {
                // The list composes its rows only while it is open or moves: when they leave, the list is closed.
                DisposableEffect(Unit) { onDispose { if (!isOpen) mounted.value = false } }
                items.forEachIndexed { index, item ->
                    GlassPopupItem(
                        text = item, selected = selected == index,
                        onClick = {
                            open = false
                            onSelect(index)
                        },
                    )
                }
            }
        }
    }
}

/** A row that opens a page or a dialog: an arrow at the right, with a value before it. */
@Composable
fun ArrowRow(
    title: String,
    note: String? = null,
    state: String? = null,
    actions: (@Composable RowScope.() -> Unit)? = null,
    start: (@Composable () -> Unit)? = null,
    onClick: () -> Unit,
) {
    BasicComponent(
        insideMargin = if (start == null) RowMargin else PaddingValues(horizontal = 16.dp, vertical = 10.dp),
        onClick = onClick,
        startAction = start,
        endActions = {
            if (actions != null) Row(Modifier.padding(end = 8.dp).align(Alignment.CenterVertically).weight(1f, fill = false)) { actions() }
            // The arrow of ArrowPreference of miuix-preference 0.9.5-rc04: the symbol Next, Light, drawn larger than its box.
            Image(
                painter = rememberSymbolPainter(MiuixIcons.Symbol.Next, weight = SymbolWeights.Light), contentDescription = null,
                modifier = Modifier.size(width = 10.dp, height = 16.dp).align(Alignment.CenterVertically)
                    .wrapContentSize(unbounded = true).size(width = 12.dp, height = 32.dp),
                colorFilter = ColorFilter.tint(MiuixTheme.colorScheme.onSurfaceVariantActions),
            )
        },
    ) {
        TitleLine(title, note)
        StateLine(state)
    }
}

/** A row of a number: its value at the right, and a tap opens a dialog with a field for it (the pattern of
 * the miuix example, component/ArrowSection.kt: "Adjust Volume"). The key Done sets the number as the button
 * does. `stored` is the value of the server as text, `submit` gets the typed text. `decimal`: the field
 * takes a dot and an exponent too. `limits`: the line under the title of the dialog. */
@Composable
fun NumberRow(
    frame: Frame,
    title: String,
    stored: String,
    decimal: Boolean,
    note: String? = null,
    state: String? = null,
    limits: String? = null,
    unit: String = "",
    actions: @Composable RowScope.() -> Unit = {},
    submit: (String) -> Unit,
) {
    var show by remember { mutableStateOf(false) }
    ArrowRow(
        title = title, note = note, state = state,
        actions = {
            actions()
            Column(Modifier.align(Alignment.CenterVertically)) { Value(stored + unit) }
        },
        onClick = { show = true },
    )
    PageDialog(show = show, title = title, summary = limits, onDismiss = { show = false }) {
        // The whole number is selected: the first typed digit takes its place.
        var typed by remember(stored) { mutableStateOf(TextFieldValue(stored, TextRange(0, stored.length))) }
        val focus = remember { FocusRequester() }
        val set = {
            show = false
            submit(typed.text)
        }
        // The cursor is in the field when the dialog opens, so the phone shows its keyboard at once.
        LaunchedEffect(Unit) { focus.requestFocus() }
        // The number keyboard of the phone, one line. Decimal also for a whole number: Compose for
        // the web writes KeyboardType.Number as inputmode="number", which is not a value of HTML, and the
        // phone then shows the letter keyboard. A character that no number has is not taken (a dot only
        // for a decimal; the characters of an exponent too, because a stored value can be written as 1e-05).
        TextField(
            value = typed,
            onValueChange = { next -> typed = next.copy(text = next.text.filter { it.isDigit() || it == '-' || (decimal && it in ".eE+") }) },
            modifier = Modifier.fillMaxWidth().padding(bottom = 16.dp).focusRequester(focus),
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Decimal, imeAction = ImeAction.Done),
            keyboardActions = KeyboardActions(onDone = { set() }),
            singleLine = true,
        )
        DialogButtons(frame.texts["back"], frame.texts["save"], onBack = { show = false }, onDone = set)
    }
}

/** A row of a text: its value at the right, and a tap opens a dialog with a field for it, as for a number. `start` is
 * the text of the field when nothing is stored. `submit` gets the typed text and tells what is wrong with it, or null:
 * the dialog closes only then, so a text that the server refuses stays in the field with the reason under it. */
@Composable
fun TextRow(
    frame: Frame,
    title: String,
    stored: String,
    shown: String,
    start: String,
    note: String? = null,
    state: String? = null,
    actions: @Composable RowScope.() -> Unit = {},
    submit: (String, (String?) -> Unit) -> Unit,
) {
    var show by remember { mutableStateOf(false) }
    ArrowRow(
        title = title, note = note, state = state,
        actions = {
            actions()
            Column(Modifier.align(Alignment.CenterVertically)) { Value(shown) }
        },
        onClick = { show = true },
    )
    PageDialog(show = show, title = title, onDismiss = { show = false }) {
        val first = stored.ifEmpty { start }
        var typed by remember(first) { mutableStateOf(TextFieldValue(first, TextRange(0, first.length))) }
        var problem by remember { mutableStateOf<String?>(null) }
        var sending by remember { mutableStateOf(false) }
        val focus = remember { FocusRequester() }
        val set = {
            // A second tap before the answer sends nothing.
            if (!sending) {
                sending = true
                submit(typed.text.trim()) { wrong ->
                    sending = false
                    problem = wrong
                    // The button took the cursor: back into the field, to correct the text at once.
                    if (wrong == null) show = false else focus.requestFocus()
                }
            }
        }
        LaunchedEffect(Unit) { focus.requestFocus() }
        TextField(
            value = typed,
            onValueChange = { next ->
                if (next.text != typed.text) problem = null
                typed = next
            },
            modifier = Modifier.fillMaxWidth().padding(bottom = 16.dp).focusRequester(focus),
            keyboardOptions = KeyboardOptions(autoCorrectEnabled = false, imeAction = ImeAction.Done),
            keyboardActions = KeyboardActions(onDone = { set() }),
            singleLine = true,
        )
        problem?.let {
            Text(it, color = MiuixTheme.colorScheme.error, fontSize = MiuixTheme.textStyles.body2.fontSize, modifier = Modifier.padding(bottom = 16.dp))
        }
        DialogButtons(frame.texts["back"], frame.texts["save"], onBack = { show = false }, onDone = set)
    }
}

/** A page with no data yet: the sign that it waits, or what went wrong (`problem`, the status of the answer that failed). */
@Composable
fun Waiting(problem: Int?, retry: () -> Unit) {
    if (problem == null) Loading() else PageColumn { Problem(problem, retry) }
}

/** What went wrong, and a button that asks again, in place of the card that the answer was for. */
@Composable
fun Problem(status: Int, retry: () -> Unit) = PageCard {
    Text(failure(status), Modifier.padding(start = 16.dp, top = 16.dp, end = 16.dp))
    TextButton(text = notice("retry").ifEmpty { "↻" }, onClick = retry, modifier = Modifier.padding(16.dp))
}

/** The sign of a page that waits for its data. */
@Composable
fun Loading() {
    Box(Modifier.fillMaxSize().padding(LocalPagePadding.current), contentAlignment = Alignment.Center) { InfiniteProgressIndicator() }
}
