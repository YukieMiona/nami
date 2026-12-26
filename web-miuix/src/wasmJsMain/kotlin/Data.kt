// Small reads of the JSON answers of the API. A missing or wrong field gives the default: the
// answer is data from the network, so nothing here throws.
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.doubleOrNull
import kotlinx.serialization.json.longOrNull

fun JsonElement?.obj(key: String): JsonObject? = (this as? JsonObject)?.get(key) as? JsonObject
fun JsonElement?.list(key: String): List<JsonElement> = ((this as? JsonObject)?.get(key) as? JsonArray) ?: emptyList()
fun JsonElement?.text(key: String): String {
    val value = (this as? JsonObject)?.get(key) as? JsonPrimitive ?: return ""
    return if (value is JsonNull) "" else value.content
}
fun JsonElement?.number(key: String): Double = ((this as? JsonObject)?.get(key) as? JsonPrimitive)?.doubleOrNull ?: 0.0
fun JsonElement?.long(key: String): Long = ((this as? JsonObject)?.get(key) as? JsonPrimitive)?.longOrNull ?: 0L
fun JsonElement?.flag(key: String): Boolean = ((this as? JsonObject)?.get(key) as? JsonPrimitive)?.booleanOrNull ?: false

/** True when the emoji font (Fluent UI Emoji) is loaded (Main.kt). A state: each text that `plain()` made
 * is drawn again with its emoji then. */
var emojiReady by mutableStateOf(false)

/** The text without the signs that the fonts cannot draw (the canvas would draw boxes). The catalogs of the
 * locales have some (⏳, 🔄, the flags of the languages). Until the emoji font is loaded: no emoji and no
 * pictographs (MiSans has none). After: only the letters of the flags go (Fluent UI Emoji has no flags), with
 * the joiner and the variation selector when no emoji stays. */
fun plain(text: String): String {
    val out = StringBuilder()
    var index = 0
    var afterEmoji = false  // the last sign that stayed is an emoji (or its joiner or selector)
    while (index < text.length) {
        val code = text.codePointAtCompat(index)
        val flag = code in 0x1F1E6..0x1F1FF
        val glue = code == 0xFE0F || code == 0x200D
        val emoji = code in 0x1F000..0x1FAFF || code in 0x2600..0x27BF || code in 0x2300..0x23FF ||
            code in 0x2B00..0x2BFF || glue || flag
        val gone = when {
            !emojiReady -> emoji
            glue -> !afterEmoji
            else -> flag
        }
        if (!gone) out.append(text, index, index + Character.charCount(code))
        afterEmoji = if (gone) afterEmoji && !flag && !glue else emoji
        index += Character.charCount(code)
    }
    return out.toString().trim().replace(Regex("[ \\t]{2,}"), " ")
}

private fun String.codePointAtCompat(index: Int): Int {
    val high = this[index]
    if (high.isHighSurrogate() && index + 1 < length && this[index + 1].isLowSurrogate()) {
        return ((high.code - 0xD800) shl 10) + (this[index + 1].code - 0xDC00) + 0x10000
    }
    return high.code
}

private object Character {
    fun charCount(code: Int): Int = if (code >= 0x10000) 2 else 1
}

/** The texts of the page in its language (`texts` of GET /api/settings); the key when one is missing.
 * `language`: the code of that language, for the dates and times that the app formats. */
class Texts(private val all: JsonElement?, val language: String) {
    operator fun get(key: String): String = plain(all.text(key)).ifEmpty { key }
    fun fill(key: String, vararg values: Pair<String, Any>): String =
        values.fold(get(key)) { text, (name, value) -> text.replace("{$name}", value.toString()) }
}
