// The miuix app of the control app: the frame (the top bar with the big title, the tab bar, a card
// for the result of a change) and its tabs. The two bars are glass: they blur the page that scrolls behind
// them (Glass.kt). The data comes from the JSON API of app/control_api.py.
import androidx.compose.animation.AnimatedContent
import androidx.compose.animation.ContentTransform
import androidx.compose.animation.core.LinearOutSlowInEasing
import androidx.compose.animation.core.tween
import androidx.compose.animation.fadeIn
import androidx.compose.animation.fadeOut
import androidx.compose.animation.slideInHorizontally
import androidx.compose.animation.slideOutHorizontally
import androidx.compose.animation.togetherWith
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.ExperimentalComposeUiApi
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import androidx.compose.ui.window.ComposeViewport
import androidx.compose.ui.platform.LocalFontFamilyResolver
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalWindowInfo
import androidx.compose.ui.text.rememberTextMeasurer
import androidx.compose.ui.unit.Constraints
import androidx.compose.ui.text.font.FontFamily
import kotlinx.browser.document
import kotlinx.browser.window
import nami.app.res.Res
import nami.app.res.misans_regular
import nami.app.res.nami_emoji
import org.jetbrains.compose.resources.ExperimentalResourceApi
import org.jetbrains.compose.resources.preloadFont
import top.yukonga.miuix.kmp.theme.defaultTextStyles
import kotlinx.serialization.json.JsonElement
import kotlinx.coroutines.delay
import top.yukonga.miuix.kmp.basic.Icon
import top.yukonga.miuix.kmp.basic.Scaffold
import top.yukonga.miuix.kmp.basic.Text
import top.yukonga.miuix.kmp.basic.TopAppBarDefaults
import top.yukonga.miuix.kmp.basic.MiuixScrollBehavior
import top.yukonga.miuix.kmp.blur.layerBackdrop
import top.yukonga.miuix.kmp.blur.rememberLayerBackdrop
import top.yukonga.miuix.kmp.glass.GlassIconButton
import top.yukonga.miuix.kmp.glass.GlassNavigationBar
import top.yukonga.miuix.kmp.glass.GlassNavigationItem
import top.yukonga.miuix.kmp.glass.GlassTopAppBar
import top.yukonga.miuix.kmp.icon.MiuixIcons
import top.yukonga.miuix.kmp.symbol.toImageVector
import top.yukonga.miuix.kmp.symbol.rememberSymbolPainter
import top.yukonga.miuix.kmp.icon.symbol.Back
import top.yukonga.miuix.kmp.icon.symbol.DigitalStatistics
import top.yukonga.miuix.kmp.icon.symbol.Info
import top.yukonga.miuix.kmp.icon.symbol.Messages
import top.yukonga.miuix.kmp.icon.symbol.Settings
import top.yukonga.miuix.kmp.theme.MiuixTheme
import top.yukonga.miuix.kmp.theme.darkColorScheme
import top.yukonga.miuix.kmp.theme.lightColorScheme

@OptIn(ExperimentalComposeUiApi::class)
fun main() {
    namiReady()
    ComposeViewport(document.body!!) {
        Themed { App() }
    }
}

/** How long the loading screen waits for the font, and the time after the load of the page when this wait ends
 * in each case: the start check of bridge.js reports a failed start at 60 s, and a slow line can use most of it
 * for the wasm. */
private const val FONT_WAIT_MS = 20_000L
private const val FONT_END_MS = 50_000L

/** The theme of miuix with the font MiSans for each text style. The canvas of Compose has no font of
 * the device, so the text of the catalogs (Chinese, Japanese) needs this font: without it, each letter is a box.
 * The canvas covers the loading screen as soon as it draws, so it draws nothing until the font is there, for at
 * most FONT_WAIT_MS and not after FONT_END_MS. */
@OptIn(ExperimentalResourceApi::class)
@Composable
fun Themed(content: @Composable () -> Unit) {
    val font by preloadFont(Res.font.misans_regular)
    val family = font?.let { FontFamily(it) }
    val resolver = LocalFontFamilyResolver.current
    var ready by remember { mutableStateOf(false) }
    LaunchedEffect(family) {
        if (family != null) {
            resolver.preload(family)
            ready = true
        }
    }
    // The font did not come: a page with boxes is better than none.
    LaunchedEffect(Unit) {
        delay(minOf(FONT_WAIT_MS, FONT_END_MS - window.performance.now().toLong()))
        ready = true
    }
    // The emoji font (Fluent UI Emoji): a preloaded font is a fallback for each glyph that MiSans has not.
    val emoji by preloadFont(Res.font.nami_emoji)
    LaunchedEffect(emoji) {
        emoji?.let {
            resolver.preload(FontFamily(it))
            emojiReady = true
        }
    }
    val base = defaultTextStyles()
    val styles = if (family == null) base else defaultTextStyles(
        main = base.main.copy(fontFamily = family), paragraph = base.paragraph.copy(fontFamily = family),
        body1 = base.body1.copy(fontFamily = family), body2 = base.body2.copy(fontFamily = family),
        button = base.button.copy(fontFamily = family), footnote1 = base.footnote1.copy(fontFamily = family),
        footnote2 = base.footnote2.copy(fontFamily = family), headline1 = base.headline1.copy(fontFamily = family),
        headline2 = base.headline2.copy(fontFamily = family), subtitle = base.subtitle.copy(fontFamily = family),
        title1 = base.title1.copy(fontFamily = family), title2 = base.title2.copy(fontFamily = family),
        title3 = base.title3.copy(fontFamily = family), title4 = base.title4.copy(fontFamily = family),
    )
    if (!ready) return
    // After the first composition is applied: the loading screen and the start check of bridge.js end.
    LaunchedEffect(Unit) { namiStarted() }
    MiuixTheme(colors = if (namiDark()) darkColorScheme() else lightColorScheme(), textStyles = styles, content = content)
}

/** The place of a page inside its tab: 0 for the home of the tab, then one more for each page that opened it. */
private fun depth(page: String?): Int = if (page == null) 0 else 1 + page.count { it == '/' }

/** The motion between two pages. A deeper page comes in from the right over the page that opened it, and leaves to
 * the right again: the way back is where it came from. The other changes (a tab) fade. The leaving page is gone first. */
private fun pageMotion(from: Pair<Int, String?>, to: Pair<Int, String?>): ContentTransform {
    val step = depth(to.second) - depth(from.second)
    if (from.first != to.first || step == 0 || namiStill()) return fadeIn(tween(220)) togetherWith fadeOut(tween(120))
    val deeper = step > 0
    val enter = slideInHorizontally(tween(280, easing = LinearOutSlowInEasing)) { width -> if (deeper) width else -width / 4 } + fadeIn(tween(200))
    val exit = slideOutHorizontally(tween(220, easing = LinearOutSlowInEasing)) { width -> if (deeper) -width / 4 else width } + fadeOut(tween(140))
    return (enter togetherWith exit).apply { targetContentZIndex = if (deeper) 1f else -1f }
}

/** The big title with at most two lines: the bar has no limit of its own, and the name of a chat can have 128
 * characters. The font measures the lines, because a capital W is as wide as a Chinese letter. */
@Composable
private fun twoLines(title: String): String {
    val measurer = rememberTextMeasurer()
    val style = MiuixTheme.textStyles.title1
    val width = LocalWindowInfo.current.containerSize.width - 2 * with(LocalDensity.current) { TopAppBarDefaults.TitlePadding.roundToPx() }
    return remember(title, width, style, measurer) {
        fun lines(text: String) = measurer.measure(text, style, constraints = Constraints(maxWidth = width.coerceAtLeast(1)))
        val whole = lines(title)
        if (whole.lineCount <= 2) return@remember title
        // Not in the middle of an emoji: its two halves stay together.
        fun cut(end: Int) = title.take(if (title[end - 1].isHighSurrogate()) end - 1 else end).trimEnd() + "…"
        var end = whole.getLineEnd(1)
        while (end > 1 && lines(cut(end)).lineCount > 2) end -= 1
        cut(end)
    }
}

@Composable
fun App() {
    var settings by remember { mutableStateOf<JsonElement?>(null) }
    var problem by remember { mutableStateOf<Int?>(null) }
    // A link can open a tab or a page: ?tab=chats, ?chat=-100123, ?group=models, ?page=models;
    // ?page=models&provider=new opens the sheet of a provider (Providers.kt); ?page=activity opens the page
    // Activity of the tab Discover, ?page=room her room.
    var tab by remember {
        mutableStateOf(
            when {
                namiQuery("chat").isNotEmpty() -> 1
                namiQuery("group").isNotEmpty() || namiQuery("page") == "models" -> 3
                namiQuery("page") == ACTIVITY_PAGE || namiQuery("page") == ROOM_PAGE -> 2
                else -> listOf("status", "chats", "discover", "settings").indexOf(namiQuery("tab")).coerceAtLeast(0)
            },
        )
    }
    // The page inside a tab (the ID of a chat, its memories, her impressions, or the name of a group), or null for the home of the tab.
    var page by remember {
        mutableStateOf(
            namiQuery("chat").ifEmpty { namiQuery("group") }.ifEmpty {
                when (namiQuery("page")) {
                    "models" -> MODELS_PAGE + namiQuery("use").let { if (it.isEmpty()) "" else "/$it" }
                    ACTIVITY_PAGE -> ACTIVITY_PAGE
                    ROOM_PAGE -> ROOM_PAGE
                    else -> null
                }
            },
        )
    }
    var message by remember { mutableStateOf("") }
    var loads by remember { mutableStateOf(0) }
    // The name of a chat or of the use of a model, by page (the page gives it), for the top bar. Two pages are there
    // during a motion, and a fast way back takes the old one again: each page has its own name.
    var names by remember { mutableStateOf(mapOf<String?, String>()) }
    // True when Telegram shows its back button; else the top bar has one.
    var telegramBack by remember { mutableStateOf(true) }
    // The question of the open dialog.
    var question by remember { mutableStateOf<Question?>(null) }
    var asking by remember { mutableStateOf(false) }
    var pageNote by remember { mutableStateOf(false) }
    LaunchedEffect(loads) {
        call("GET", "/api/settings") { answer ->
            when {
                answer.status == 200 -> {
                    settings = answer.body
                    // Some names are texts of the app: with a new language each page gives its name again.
                    if (appLanguage != answer.body.text("language")) names = emptyMap()
                    appLanguage = answer.body.text("language")
                    problem = null
                }
                // A reload after a change failed: the data that is on the page stays.
                settings != null -> message = failure(answer.status)
                else -> problem = answer.status
            }
        }
    }
    // Back from a page goes to the page that it is part of ("-100123/memories" to "-100123"), or to the home of the tab.
    val back = { page = page?.substringBeforeLast('/', "")?.ifEmpty { null } }
    LaunchedEffect(page) { telegramBack = namiBack(page != null) { back() } }
    // The result of a change goes away after 4 seconds.
    LaunchedEffect(message) {
        if (message.isNotEmpty()) {
            delay(4000)
            message = ""
        }
    }
    // The names of the tabs come with the settings: no bar before them.
    if (settings == null) {
        Waiting(problem) { problem = null; loads += 1 }
        return
    }
    val texts = Texts(settings.obj("texts"), settings.text("language").ifEmpty { "en" })
    fun frameOf(shown: String?) = Frame(
        settings, texts, reload = { loads += 1 }, tell = { message = it }, open = { page = it }, name = { names = names + (shown to it) },
        ask = { asked -> question = asked; asking = true },
    )
    val tabs = listOf(
        texts["tab_status"] to MiuixIcons.Symbol.Info,
        texts["tab_chats"] to MiuixIcons.Symbol.Messages,
        texts["tab_discover"] to MiuixIcons.Symbol.DigitalStatistics,
        texts["tab_settings"] to MiuixIcons.Symbol.Settings,
    )
    val title = when {
        tab == 1 && page != null -> names[page]
        tab == 2 && page == ACTIVITY_PAGE -> texts["activity"]
        tab == 2 && page == ROOM_PAGE -> texts["room"]
        tab == 3 && page == MODELS_PAGE -> texts["models_row"]
        tab == 3 && page?.startsWith("$MODELS_PAGE/") == true -> names[page]
        tab == 3 && page == ABOUT_PAGE -> texts["row_about"]
        tab == 3 -> settings.list("groups").firstOrNull { it.text("name") == page }?.text("title")
        else -> null
    } ?: tabs[tab].first
    // The big title collapses into the top bar when the page scrolls (miuix), so the list gets the screen.
    val scroll = MiuixScrollBehavior()
    // The recording of the page content, for the blur of the glass layers. The bars, the dialogs and the
    // popups are outside it (a layer that records itself draws nothing). Null while the blur is off: each
    // glass component then has its opaque fill.
    LaunchedEffect(Unit) { namiBlurWatch { blurOn = false } }
    val backdrop = if (blurOn) rememberLayerBackdrop(backgroundColor = MiuixTheme.colorScheme.surface) else null
    CompositionLocalProvider(LocalBackdrop provides backdrop) {
        Scaffold(
            topBar = {
                GlassTopAppBar(
                    title = title,
                    largeTitle = twoLines(title),
                    backdrop = backdrop,
                    progressiveBlur = backdrop != null,
                    scrollBehavior = scroll,
                    navigationIcon = {
                        if (page != null && !telegramBack) {
                            GlassIconButton(onClick = { back() }) { Icon(painter = rememberSymbolPainter(MiuixIcons.Symbol.Back), contentDescription = null, tint = MiuixTheme.colorScheme.onSurface) }
                        }
                    },
                    actions = {
                        // The note of the page Models: a long text, so the (i) button of the bar opens a sheet.
                        if (page?.substringBefore('/') == MODELS_PAGE) {
                            GlassIconButton(onClick = { pageNote = true }) { Icon(painter = rememberSymbolPainter(MiuixIcons.Symbol.Info), contentDescription = null, tint = MiuixTheme.colorScheme.onSurface) }
                        }
                    },
                )
            },
            bottomBar = {
                GlassNavigationBar(
                    items = tabs.map { (label, icon) -> GlassNavigationItem(remember(icon) { icon.toImageVector() }, label = label) },
                    selectedIndex = tab,
                    onSelect = { index -> tab = index; page = null; message = "" },
                    backdrop = backdrop,
                    modifier = Modifier.fillMaxWidth().padding(horizontal = 24.dp).padding(bottom = 12.dp),
                )
            },
        ) { padding ->
            // The page scrolls under the two bars (PageColumn has their heights as its padding and moves the big
            // title), as the lists of the miuix example do. A change of the page moves with pageMotion().
            Box(Modifier.fillMaxSize()) {
                // The recording is outside the spring of a page (PageColumn), so the picture that the bars blur
                // does not move with the spring (KeiHome, playbook section 5).
                Box(Modifier.fillMaxSize().then(if (backdrop != null) Modifier.layerBackdrop(backdrop) else Modifier)) {
                    CompositionLocalProvider(LocalPagePadding provides padding, LocalPageScroll provides scroll) {
                        AnimatedContent(
                            targetState = tab to page,
                            transitionSpec = { pageMotion(initialState, targetState) },
                        ) { (shownTab, shownPage) ->
                            val frame = frameOf(shownPage)
                            when {
                                shownTab == 0 -> StatusTab(texts)
                                shownTab == 1 -> ChatsTab(frame, shownPage)
                                shownTab == 2 -> DiscoverTab(frame, shownPage)
                                else -> SettingsTab(frame, shownPage)
                            }
                        }
                    }
                }
                // The result of a change: a card over the top of the page.
                if (message.isNotEmpty()) Column(Modifier.padding(padding)) { PageCard { Text(message, Modifier.padding(16.dp)) } }
                TextSheet(pageNote, title, texts["models_about"]) { pageNote = false }
                // A question before a change: a glass dialog.
                PageDialog(show = asking, title = question?.text, onDismiss = { asking = false }) {
                    DialogButtons(
                        texts["back"], question?.button ?: "", risk = question?.destroys == true, onBack = { asking = false },
                        onDone = {
                            asking = false
                            question?.action?.invoke()
                        },
                    )
                }
            }
        }
    }
}
