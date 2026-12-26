// The glass layers of the app: the layers above the content (the top bar, the tab bar, a popup, a
// sheet, a dialog) take a blur of the page behind them. The cards of a page stay plain miuix.
//
// The pattern is that of the Android app KeiHome (https://github.com/hosizoraru/KeiHome, commit 49806a1,
// Apache-2.0; its docs/miuix-os4-playbook.md, sections 3 to 8): one recording of the page content, which
// the layers outside it read (ui/main/MainScreen.kt); a note of a row behind an (i) button beside its
// title, a short one as a popup that grows from the button and a long one as a sheet
// (ui/components/Os4InfoPopup.kt, Os4ExplanationContent.kt, Os4DetailsSheet.kt); a dialog with button
// roles (ui/components/Os4Dialogs.kt). No file of KeiHome is copied; the functions that follow one of its
// files name it. The components are those of miuix-glass 0.9.5-rc02
// (https://github.com/compose-miuix-ui/miuix, Copyright 2026, compose-miuix-ui contributors, Apache-2.0).
import androidx.compose.animation.EnterTransition
import androidx.compose.animation.ExitTransition
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.runtime.staticCompositionLocalOf
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.layout.onGloballyPositioned
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.DpSize
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import top.yukonga.miuix.kmp.basic.Icon
import top.yukonga.miuix.kmp.basic.IconButton
import top.yukonga.miuix.kmp.basic.Text
import top.yukonga.miuix.kmp.blur.Backdrop
import top.yukonga.miuix.kmp.glass.GlassBottomSheet
import top.yukonga.miuix.kmp.glass.GlassCard
import top.yukonga.miuix.kmp.glass.GlassDialog
import top.yukonga.miuix.kmp.glass.GlassDialogButton
import top.yukonga.miuix.kmp.glass.GlassDialogButtonRole
import top.yukonga.miuix.kmp.glass.GlassPopupSizing
import top.yukonga.miuix.kmp.glass.GlassTransformPopup
import top.yukonga.miuix.kmp.glass.glassPopupAnchor
import top.yukonga.miuix.kmp.glass.glassPopupAnchorContent
import top.yukonga.miuix.kmp.glass.rememberGlassPopupAnchor
import top.yukonga.miuix.kmp.icon.MiuixIcons
import top.yukonga.miuix.kmp.symbol.rememberSymbolPainter
import top.yukonga.miuix.kmp.icon.symbol.Info
import top.yukonga.miuix.kmp.theme.LocalContentColor
import top.yukonga.miuix.kmp.theme.MiuixTheme
import top.yukonga.miuix.kmp.utils.MiuixPopupUtils.Companion.PopupLayout

/** The recording of the page content that the glass layers blur, or null while the blur is off: each
 * glass component then has its opaque fill. The frame gives it (Main.kt). */
val LocalBackdrop = staticCompositionLocalOf<Backdrop?> { null }

/** True while the glass layers blur the page. bridge.js gives the start value (`namiBlur`) and turns it off
 * when the frames of a scroll are too slow on this device (`namiBlurWatch`). */
var blurOn by mutableStateOf(namiBlur())

/** The weight of a note for the choice between a popup and a sheet: the number of its characters, where a
 * Chinese or Japanese character counts 2 (it is about 2 Latin characters wide). The rule and its limit of
 * 200 are those of KeiHome (Os4ExplanationContent.kt, `explanationVisualUnits`, `shouldUseSheetForExplanation`). */
fun noteIsLong(text: String): Boolean = text.sumOf { (if (it.code >= 0x2E80) 2 else 1).toInt() } > 200 || text.count { it == '\n' } >= 3

/** The (i) button of a note: a short note opens as a popup that grows from the button, a long one as a
 * sheet with `title` (the sheet covers the row, so it names it). After KeiHome, Os4InfoPopup.kt
 * (`Os4TitleInfoButton`, `Os4InfoTriggerCore`): the popup is in the popup host of the Scaffold, it opens
 * after the host has a size, and it leaves the host when its closing motion has ended. */
@Composable
fun InfoButton(title: String, text: String, tint: Color = MiuixTheme.colorScheme.onSurfaceVariantSummary) {
    val backdrop = LocalBackdrop.current
    if (noteIsLong(text)) {
        var show by remember { mutableStateOf(false) }
        IconButton(onClick = { show = true }, minWidth = 30.dp, minHeight = 28.dp, holdDownState = show) {
            Icon(painter = rememberSymbolPainter(MiuixIcons.Symbol.Info), contentDescription = title, modifier = Modifier.size(18.dp), tint = tint)
        }
        TextSheet(show, title, text) { show = false }
        return
    }
    var open by remember { mutableStateOf(false) }
    val mounted = remember { mutableStateOf(false) }
    val anchor = rememberGlassPopupAnchor()
    val active = MiuixTheme.colorScheme.primary
    IconButton(
        onClick = {
            mounted.value = true
            open = true
        },
        modifier = Modifier.glassPopupAnchor(anchor, cornerRadius = 15.dp),
        minWidth = 30.dp, minHeight = 28.dp, holdDownState = open,
    ) {
        Icon(
            painter = rememberSymbolPainter(MiuixIcons.Symbol.Info), contentDescription = title, modifier = Modifier.size(18.dp).glassPopupAnchorContent(anchor),
            tint = if (open) active else tint,
        )
    }
    if (!mounted.value) return
    val isOpen by rememberUpdatedState(open)
    PopupLayout(
        visible = mounted, enableWindowDim = false, enableBackHandler = false,
        enterTransition = EnterTransition.None, exitTransition = ExitTransition.None,
    ) {
        var ready by remember { mutableStateOf(false) }
        Box(Modifier.fillMaxSize().onGloballyPositioned { ready = true }) {
            GlassTransformPopup(
                show = open && ready,
                onDismissRequest = { open = false },
                anchor = anchor,
                backdrop = backdrop,
                anchorContent = { Icon(painter = rememberSymbolPainter(MiuixIcons.Symbol.Info), contentDescription = null, modifier = Modifier.size(18.dp), tint = active) },
                sizing = GlassPopupSizing(minWidth = 240.dp, maxWidth = 308.dp, safeMargin = 16.dp),
                horizontalAlignment = Alignment.Start,
                gap = 6.dp,
                contentPadding = PaddingValues(horizontal = 18.dp, vertical = 16.dp),
            ) {
                // The popup composes this text only while it is open or moves: when it leaves, the popup is closed.
                DisposableEffect(Unit) { onDispose { if (!isOpen) mounted.value = false } }
                NoteText(text)
            }
        }
    }
}

/** The text of a note: the size of a summary of miuix, with a line height of 1.5 for reading. */
@Composable
private fun NoteText(text: String, modifier: Modifier = Modifier) {
    val style = MiuixTheme.textStyles.body2
    Text(text, modifier = modifier, style = style.copy(lineHeight = (style.fontSize.value * 1.5f).sp), color = MiuixTheme.colorScheme.onSurface)
}

/** A sheet with one long text (after KeiHome, Os4DetailsSheet.kt: the text is in a card on the glass, and
 * the sheet is at most 70 % of the height of 860 dp of a phone, so the text scrolls inside it). */
@Composable
fun TextSheet(show: Boolean, title: String, text: String, onDismiss: () -> Unit) {
    GlassBottomSheet(onDismissRequest = onDismiss, show = show, backdrop = LocalBackdrop.current, title = title, insideMargin = DpSize(12.dp, 0.dp)) { padding ->
        Column(Modifier.fillMaxWidth().heightIn(max = 600.dp).verticalScroll(rememberScrollState()).padding(padding).padding(bottom = 24.dp)) {
            GlassCard(Modifier.fillMaxWidth(), insideMargin = PaddingValues(16.dp)) { NoteText(text) }
        }
    }
}

/** The title of a row, with the (i) button of its note beside it when the row has one. A long title is
 * cut, so the button stays on the row (KeiHome, `Os4ExplainedTitleRow`). */
@Composable
fun TitleLine(title: String, note: String?, enabled: Boolean = true) {
    Row(verticalAlignment = Alignment.CenterVertically) {
        Text(
            title, modifier = Modifier.weight(1f, fill = false), fontSize = MiuixTheme.textStyles.headline1.fontSize, fontWeight = FontWeight.Medium,
            color = if (enabled) MiuixTheme.colorScheme.onBackground else MiuixTheme.colorScheme.disabledOnSecondaryVariant,
            maxLines = 2, overflow = TextOverflow.Ellipsis,
        )
        if (!note.isNullOrEmpty()) {
            Spacer(Modifier.width(2.dp))
            // The button works also on a row that cannot change: the note tells why.
            InfoButton(title, note)
        }
    }
}

/** A dialog of the app: glass over the page (KeiHome, Os4Dialogs.kt). */
@Composable
fun PageDialog(show: Boolean, title: String?, summary: String? = null, onDismiss: () -> Unit, content: @Composable () -> Unit) {
    GlassDialog(onDismissRequest = onDismiss, show = show, backdrop = LocalBackdrop.current, title = title, summary = summary, content = content)
}

/** The two buttons of a dialog: back, and the action in the color of its role (`risk`: a change that takes
 * something away for good, in the error color). */
@Composable
fun DialogButtons(back: String, done: String, risk: Boolean = false, onBack: () -> Unit, onDone: () -> Unit) {
    Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
        GlassDialogButton(onClick = onBack, modifier = Modifier.weight(1f)) {
            Text(back, style = MiuixTheme.textStyles.button, color = LocalContentColor.current, maxLines = 1)
        }
        GlassDialogButton(onClick = onDone, modifier = Modifier.weight(1f), role = if (risk) GlassDialogButtonRole.Destructive else GlassDialogButtonRole.Primary) {
            Text(done, style = MiuixTheme.textStyles.button, color = LocalContentColor.current, maxLines = 1)
        }
    }
}
