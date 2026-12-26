// Her room, drawn as blocks from the corner between the south and the east wall, and the list of her things with
// her notes. GET /api/room has the size of the room and each thing; only she changes it, so the page has no control.
// The shape of each kind is here (`shape`); the room itself and its rules are in app/room.py.
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.drawscope.DrawScope
import androidx.compose.ui.graphics.lerp
import kotlinx.serialization.json.JsonElement
import top.yukonga.miuix.kmp.basic.BasicComponent

/** The name of the page in the frame. */
const val ROOM_PAGE = "room"

@Composable
fun RoomPage() {
    var room by remember { mutableStateOf<JsonElement?>(null) }
    var problem by remember { mutableStateOf<Int?>(null) }
    var loads by remember { mutableStateOf(0) }
    LaunchedEffect(loads) {
        call("GET", "/api/room") { answer -> if (answer.status == 200) room = answer.body else problem = answer.status }
    }
    val now = room
    if (now == null) {
        Waiting(problem) { problem = null; loads += 1 }
        return
    }
    val things = now.list("things")
    val blocks = remember(now) { blocksOf(now) }
    PageColumn {
        PageCard {
            Canvas(Modifier.fillMaxWidth().aspectRatio(WIDE / HIGH)) { drawRoom(now.number("x"), now.number("y"), isNight(now), blocks) }
        }
        if (things.isNotEmpty()) PageCard {
            for (thing in things) BasicComponent(title = plain(thing.text("name")), summary = plain(thing.text("note")).ifEmpty { null })
        }
    }
}

private fun isNight(room: JsonElement): Boolean = room.long("hour") !in 6L..18L

/** A box in metres: x from the west wall to the east, s from the north wall to the south, z up. `lit`: it gives light. */
private class Block(val x0: Double, val s0: Double, val z0: Double, val x1: Double, val s1: Double, val z1: Double, val color: Color, val lit: Boolean = false) {
    /** True when this block is farther from the viewer (south-east, above) than `other`, so it is drawn first. */
    fun behind(other: Block): Boolean = x1 <= other.x0 + EDGE || s1 <= other.s0 + EDGE || z1 <= other.z0 + EDGE
    /** True when the two take a part of the same floor. */
    fun covers(other: Block): Boolean = x0 < other.x1 && other.x0 < x1 && s0 < other.s1 && other.s0 < s1
    fun moved(x: Double, s: Double, z: Double) = Block(x0 + x, s0 + s, z0 + z, x1 + x, s1 + s, z1 + z, color, lit)
}

private const val EDGE = 1e-6
private const val WALL_HIGH = 2.4

/** The size of the picture in metres of its scale: the floor of 6 by 4 metres, the walls, and a margin. */
private const val WIDE = 9.4f
private const val HIGH = 8.1f

private val Wood = Color(0xFFB58454)
private val DarkWood = Color(0xFF7F5836)
private val Leaf = Color(0xFF5E9F4E)
private val Colours = mapOf(
    "white" to Color(0xFFF2EFE8), "black" to Color(0xFF3A3A40), "grey" to Color(0xFF9A9CA3), "brown" to Color(0xFF8A5F3F),
    "beige" to Color(0xFFE0CDA9), "red" to Color(0xFFC94F4A), "orange" to Color(0xFFE38B3C), "yellow" to Color(0xFFF1CB4C),
    "green" to Color(0xFF6AA85A), "teal" to Color(0xFF3F9C98), "blue" to Color(0xFF5B8DD6), "navy" to Color(0xFF34477E),
    "purple" to Color(0xFF8C6BC0), "pink" to Color(0xFFE995B4), "wood" to Wood,
)

/** The blocks of a thing in its own square, before its turn, with its width and its depth in metres. */
private class Shape(val width: Double, val depth: Double, val top: Double, vararg val blocks: Block)

private fun legs(width: Double, depth: Double, high: Double, thick: Double, color: Color): Array<Block> =
    listOf(0.0 to 0.0, width - thick to 0.0, 0.0 to depth - thick, width - thick to depth - thick)
        .map { (x, s) -> Block(x, s, 0.0, x + thick, s + thick, high, color) }.toTypedArray()

private fun shape(kind: String, item: String, color: Color): Shape = when {
    kind == "bed" -> Shape(
        2.0, 1.0, 0.47, Block(0.0, 0.0, 0.0, 0.1, 1.0, 0.8, Wood), Block(0.1, 0.0, 0.0, 2.0, 1.0, 0.25, Wood),
        Block(0.1, 0.04, 0.25, 1.96, 0.96, 0.4, Colours.getValue("white")), Block(0.16, 0.2, 0.4, 0.5, 0.8, 0.5, Colours.getValue("white")),
        Block(0.6, 0.04, 0.4, 1.96, 0.96, 0.47, color),
    )
    kind == "desk" -> Shape(1.5, 1.0, 0.75, *legs(1.5, 1.0, 0.66, 0.1, DarkWood), Block(0.0, 0.0, 0.66, 1.5, 1.0, 0.75, color))
    kind == "chair" -> Shape(0.5, 0.5, 0.45, *legs(0.5, 0.5, 0.38, 0.08, DarkWood), Block(0.0, 0.0, 0.38, 0.5, 0.5, 0.45, color), Block(0.0, 0.0, 0.45, 0.5, 0.07, 0.95, color))
    kind == "shelf" && item == "chest" -> Shape(
        1.0, 0.5, 0.62, Block(0.08, 0.03, 0.0, 0.92, 0.47, 0.4, color), Block(0.08, 0.03, 0.4, 0.92, 0.47, 0.44, DarkWood),
        Block(0.08, 0.03, 0.44, 0.92, 0.47, 0.62, color), Block(0.45, 0.47, 0.34, 0.55, 0.5, 0.5, Colours.getValue("grey")),
    )
    kind == "shelf" -> Shape(
        1.0, 0.5, 1.4, Block(0.0, 0.0, 0.0, 1.0, 0.05, 1.35, DarkWood), Block(0.0, 0.05, 0.0, 0.06, 0.5, 1.35, color),
        Block(0.94, 0.05, 0.0, 1.0, 0.5, 1.35, color), Block(0.06, 0.05, 0.05, 0.94, 0.5, 0.1, color),
        Block(0.06, 0.05, 0.48, 0.94, 0.5, 0.53, color), Block(0.06, 0.05, 0.9, 0.94, 0.5, 0.95, color), Block(0.0, 0.0, 1.35, 1.0, 0.5, 1.4, color),
    )
    kind == "lamp" && item == "torch" -> Shape(0.5, 0.5, 0.0, Block(0.21, 0.21, 0.0, 0.29, 0.29, 0.6, Wood), Block(0.19, 0.19, 0.6, 0.31, 0.31, 0.74, color, lit = true))
    kind == "lamp" -> Shape(
        0.5, 0.5, 0.0, Block(0.12, 0.12, 0.0, 0.38, 0.38, 0.05, DarkWood), Block(0.22, 0.22, 0.05, 0.28, 0.28, 1.1, DarkWood),
        Block(0.1, 0.1, 1.1, 0.4, 0.4, 1.42, color, lit = true),
    )
    // A flower: a stem and a head in its colour. A green plant has leaves only.
    kind == "plant" -> Shape(
        0.5, 0.5, 0.0, Block(0.14, 0.14, 0.0, 0.36, 0.36, 0.2, Color(0xFFB4653F)),
        *(if (color == Colours["green"]) arrayOf(Block(0.21, 0.21, 0.2, 0.29, 0.29, 0.4, DarkWood), Block(0.06, 0.06, 0.4, 0.44, 0.44, 0.82, Leaf))
        else arrayOf(Block(0.22, 0.22, 0.2, 0.28, 0.28, 0.48, Leaf), Block(0.13, 0.13, 0.48, 0.37, 0.37, 0.66, color))),
    )
    kind == "rug" -> Shape(2.0, 1.5, 0.0, Block(0.0, 0.0, 0.0, 2.0, 1.5, 0.02, color), Block(0.15, 0.15, 0.02, 1.85, 1.35, 0.03, lerp(color, Color.White, 0.35f)))
    kind == "cup" -> Shape(0.14, 0.14, 0.0, Block(0.0, 0.0, 0.0, 0.14, 0.14, 0.15, color))
    kind == "book" -> Shape(0.26, 0.2, 0.0, Block(0.0, 0.0, 0.0, 0.26, 0.2, 0.06, color))
    else -> Shape(0.24, 0.24, 0.0, Block(0.0, 0.0, 0.0, 0.24, 0.24, 0.24, color))
}

/** The shape after a turn of 0, 90, 180 or 270 degrees. */
private fun Shape.turned(turn: Long): Shape {
    fun each(swap: Boolean, change: (Block) -> Block) = Shape(if (swap) depth else width, if (swap) width else depth, top, *blocks.map(change).toTypedArray())
    return when (turn) {
        90L -> each(true) { Block(depth - it.s1, it.x0, it.z0, depth - it.s0, it.x1, it.z1, it.color, it.lit) }
        180L -> each(false) { Block(width - it.x1, depth - it.s1, it.z0, width - it.x0, depth - it.s0, it.z1, it.color, it.lit) }
        270L -> each(true) { Block(it.s0, width - it.x1, it.z0, it.s1, width - it.x0, it.z1, it.color, it.lit) }
        else -> this
    }
}

/** The items with the ones behind first. Two things that hide each other in a circle keep their order. */
private fun <T> backToFront(items: List<T>, behind: (T, T) -> Boolean): List<T> {
    val left = items.toMutableList()
    return List(items.size) {
        val next = left.firstOrNull { one -> left.none { it !== one && behind(it, one) && !behind(one, it) } } ?: left.first()
        left.remove(next)
        next
    }
}

/** A thing with its place: the space that it takes on the floor, for the order, and its blocks from back to front. */
private class Placed(val space: Block, val blocks: List<Block>)

private fun blocksOf(room: JsonElement): List<Block> {
    val deep = room.number("y")
    val all = room.list("things")
    fun shapeOf(thing: JsonElement) = shape(thing.text("kind"), thing.text("item"), Colours[thing.text("colour")] ?: Wood).turned(thing.long("turn"))
    /** A thing on the floor with its blocks: its own, those of the things under it and those of the things on its top. */
    fun place(thing: JsonElement, under: List<Placed> = emptyList()): Placed {
        val form = shapeOf(thing)
        val x = thing.number("x") - form.width / 2
        val s = deep - thing.number("y") - form.depth / 2
        // What lies on it: side by side along the middle of its top.
        val onTop = all.filter { it.text("on") == thing.text("id") }
        val above = onTop.flatMapIndexed { index, one ->
            val part = (index + 0.5) / onTop.size
            val own = shapeOf(one)
            val (dx, ds) = if (form.width >= form.depth) form.width * part to form.depth / 2 else form.width / 2 to form.depth * part
            own.blocks.map { it.moved(x + dx - own.width / 2, s + ds - own.depth / 2, form.top) }
        }
        val rug = thing.text("kind") == "rug"
        return Placed(
            Block(x, s, if (rug) -1.0 else 0.0, x + form.width, s + form.depth, if (rug) 0.0 else 3.0, Wood),
            backToFront(form.blocks.map { it.moved(x, s, 0.0) } + under.flatMap { it.blocks } + above) { a, b -> a.behind(b) },
        )
    }
    // A small thing can lie on the floor under a desk: then it is a part of the desk, so that the top hides it.
    val (small, large) = all.filter { it.text("on") == "floor" }.partition { it.text("kind") in setOf("cup", "book", "thing") }
    val loose = small.map { place(it) }.toMutableList()
    val placed = large.map { thing ->
        val space = place(thing).space
        val under = if (thing.text("kind") == "rug") emptyList() else loose.filter { it.space.covers(space) }
        loose.removeAll(under)
        place(thing, under)
    } + loose
    // The posters of the two walls that the picture shows, side by side. She gives a wall, and no place on it.
    val posters = listOf("north", "west").flatMap { wall ->
        val here = all.filter { it.text("on") == wall }
        here.mapIndexed { index, one ->
            val color = Colours[one.text("colour")] ?: Wood
            // The window is in the middle of the north wall: the posters go to its left and to its right.
            val part = (index / 2 + 1.0) / (here.size / 2 + 2.0)
            if (wall == "north") {
                val middle = if (index % 2 == 0) 2.2 * part else room.number("x") - 2.2 * part
                Block(middle - 0.3, 0.0, 1.05, middle + 0.3, 0.03, 1.85, color)
            } else {
                val middle = deep * (index + 1.0) / (here.size + 1.0)
                Block(0.0, middle - 0.3, 1.05, 0.03, middle + 0.3, 1.85, color)
            }
        }
    }
    return posters + backToFront(placed) { a, b -> a.space.behind(b.space) }.flatMap { it.blocks }
}

private fun DrawScope.drawRoom(wide: Double, deep: Double, night: Boolean, blocks: List<Block>) {
    val metre = size.width / WIDE
    val origin = Offset(((deep * COS + 0.35) * metre).toFloat(), ((WALL_HIGH + 0.35) * metre).toFloat())
    fun at(x: Double, s: Double, z: Double) = Offset(origin.x + ((x - s) * COS * metre).toFloat(), origin.y + (((x + s) * 0.5 - z) * metre).toFloat())
    fun shade(color: Color, light: Float, lit: Boolean = false): Color {
        val dark = if (night && !lit) 0.55f else 1f
        return Color(color.red * light * dark, color.green * light * dark, color.blue * light * (if (night && !lit) 0.72f else 1f))
    }
    fun face(color: Color, a: Offset, b: Offset, c: Offset, d: Offset) {
        val path = Path()
        path.moveTo(a.x, a.y)
        for (point in listOf(b, c, d)) path.lineTo(point.x, point.y)
        path.close()
        drawPath(path, color)
    }
    fun line(a: Offset, b: Offset, color: Color, thick: Double) = drawLine(color, a, b, strokeWidth = (thick * metre).toFloat())

    face(shade(Color(0xFFEFE3CF), 0.92f), at(0.0, 0.0, 0.0), at(wide, 0.0, 0.0), at(wide, 0.0, WALL_HIGH), at(0.0, 0.0, WALL_HIGH))
    face(shade(Color(0xFFEFE3CF), 0.82f), at(0.0, 0.0, 0.0), at(0.0, deep, 0.0), at(0.0, deep, WALL_HIGH), at(0.0, 0.0, WALL_HIGH))
    face(shade(Color(0xFFD3A877), 1f), at(0.0, 0.0, 0.0), at(wide, 0.0, 0.0), at(wide, deep, 0.0), at(0.0, deep, 0.0))
    // The boards of the floor: one for each half metre, as the grid on which she puts her things.
    var board = 0.5
    while (board < deep) {
        line(at(0.0, board, 0.0), at(wide, board, 0.0), shade(Color(0xFFB98C5C), 1f), 0.02)
        board += 0.5
    }
    // The window in the north wall: the sky of her hour.
    val left = wide / 2 - 0.65
    val right = wide / 2 + 0.65
    face(if (night) Color(0xFF1B2750) else Color(0xFFA9D8F5), at(left, 0.0, 0.95), at(right, 0.0, 0.95), at(right, 0.0, 1.95), at(left, 0.0, 1.95))
    if (night) for ((x, z) in listOf(0.2 to 0.75, 0.45 to 0.4, 0.85 to 0.82, 1.1 to 0.5)) {
        drawCircle(Color.White, radius = 0.025f * metre, center = at(left + x, 0.0, 0.95 + z))
    }
    val bar = shade(Color(0xFFFFFFFF), 0.95f)
    for ((a, b) in listOf(left to 0.95, right to 1.95)) {
        line(at(a, 0.0, 0.95), at(a, 0.0, 1.95), bar, 0.07)
        line(at(left, 0.0, b), at(right, 0.0, b), bar, 0.07)
    }
    line(at(wide / 2, 0.0, 0.95), at(wide / 2, 0.0, 1.95), bar, 0.05)
    line(at(left, 0.0, 1.45), at(right, 0.0, 1.45), bar, 0.05)

    for (block in blocks) with(block) {
        if (lit && night) {
            val middle = at((x0 + x1) / 2, (s0 + s1) / 2, (z0 + z1) / 2)
            drawCircle(Brush.radialGradient(listOf(color.copy(alpha = 0.55f), color.copy(alpha = 0f)), middle, 1.4f * metre), radius = 1.4f * metre, center = middle)
        }
        face(shade(color, 0.84f, lit), at(x0, s1, z0), at(x1, s1, z0), at(x1, s1, z1), at(x0, s1, z1))
        face(shade(color, 0.7f, lit), at(x1, s0, z0), at(x1, s1, z0), at(x1, s1, z1), at(x1, s0, z1))
        face(shade(color, 1f, lit), at(x0, s0, z1), at(x1, s0, z1), at(x1, s1, z1), at(x0, s1, z1))
    }
}

private const val COS = 0.8660254037844386
