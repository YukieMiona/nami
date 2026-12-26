// The calls into bridge.js (the page): requests to the API with the initData of Telegram, and
// Telegram.WebApp. Kotlin/Wasm calls JavaScript only through such external functions.
@file:OptIn(ExperimentalWasmJsInterop::class)

import kotlin.js.ExperimentalWasmJsInterop
import kotlin.js.JsString
import kotlin.js.Promise
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.int
import kotlinx.serialization.json.jsonPrimitive

@JsFun("(method, path, body) => window.namiCall(method, path, body)")
private external fun namiCall(method: String, path: String, body: String?): Promise<JsString>

@JsFun("() => window.namiDark()")
external fun namiDark(): Boolean

@JsFun("() => window.namiReady()")
external fun namiReady()

@JsFun("() => window.namiStarted()")
external fun namiStarted()

@JsFun("(shown, onBack) => window.namiBack(shown, onBack)")
external fun namiBack(shown: Boolean, onBack: () -> Unit): Boolean

@JsFun("(name) => window.namiQuery(name)")
external fun namiQuery(name: String): String

/** True when the glass layers blur the page at the start (bridge.js). */
@JsFun("() => window.namiBlur()")
external fun namiBlur(): Boolean

/** bridge.js calls `onSlow` once when the frames of a scroll are too slow with the blur. */
@JsFun("(onSlow) => window.namiBlurWatch(onSlow)")
external fun namiBlurWatch(onSlow: () -> Unit)

/** Open a page of a provider (the page that makes a key) outside the app. Only an https address opens. */
@JsFun("(url) => window.namiOpen(url)")
external fun namiOpen(url: String)

/** The IANA name of the time zone of this device; "" when the browser does not tell it. */
@JsFun("() => Intl.DateTimeFormat().resolvedOptions().timeZone || ''")
external fun namiZone(): String

/** True when the device asks for less motion. */
@JsFun("() => window.matchMedia('(prefers-reduced-motion: reduce)').matches")
external fun namiStill(): Boolean

@JsFun("(name, language) => window.namiNotice(name, language)")
private external fun namiNotice(name: String, language: String): String

/** The language of the app, after the settings came; "" before: then a notice has the language of Telegram. */
var appLanguage = ""

/** A notice of `PAGE_NOTICES` (app/control_api.py): the texts that the app needs when the API gives none. */
fun notice(name: String): String = namiNotice(name, appLanguage)

/** What went wrong, for a person. The status is in the log of the server. */
fun failure(status: Int): String = notice(
    when (status) {
        0 -> "no_connection"
        401 -> "sign_in_old"
        else -> "no_answer"
    },
).ifEmpty { "($status)" }

/** The answer of one request: the HTTP status (0 when no answer arrived) and the JSON body, or null. */
data class Answer(val status: Int, val body: JsonElement?)

private val json = Json { ignoreUnknownKeys = true }

/** One request to the API. `done` gets the answer; it runs on the thread of the page. */
fun call(method: String, path: String, body: String? = null, done: (Answer) -> Unit) {
    namiCall(method, path, body).then { text ->
        val outer = runCatching { json.parseToJsonElement(text.toString()) as JsonObject }.getOrNull()
        val status = outer?.get("status")?.jsonPrimitive?.int ?: 0
        val inner = outer?.get("body")?.jsonPrimitive?.content?.let { runCatching { json.parseToJsonElement(it) }.getOrNull() }
        done(Answer(status, inner))
        null
    }
}
